"""Agent-facing read of a budget key's own limits and spending."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import agent_budgets
from app.config import get_settings
from app.models import AgentBudgetKey, Merchant
from tests.conftest import bearer
from tests.test_agent_budgets import _make_account

PATH = "/v1/agent/limits"
HEADER = "X-KasGate-Agent-Key"
NOW = datetime(2026, 12, 30, 23, 59, 59, tzinfo=UTC)


async def issue(
    client: httpx.AsyncClient,
    owner_key: str,
    *,
    label: str = "Agent",
    per_call: int = 10,
    daily: int = 100,
    total: int = 1000,
    expires_at: datetime | None = None,
) -> tuple[str, str]:
    payload: dict[str, Any] = {
        "label": label,
        "max_per_call_sompi": per_call,
        "daily_limit_sompi": daily,
        "total_limit_sompi": total,
    }
    if expires_at is not None:
        payload["expires_at"] = expires_at.isoformat()
    response = await client.post("/api/agent-budgets/keys", headers=bearer(owner_key), json=payload)
    assert response.status_code == 201, response.text
    data = response.json()
    return str(data["key"]), str(data["item"]["id"])


async def test_valid_key_returns_only_its_own_limits_and_no_owner_data(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_budgets, "_now", lambda: NOW)
    owner_id, owner_key = await _make_account(sessionmaker, name="Private Owner Name")
    expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(days=3650)
    first, first_id = await issue(client, owner_key, label="First private label", expires_at=expiry)
    second, second_id = await issue(client, owner_key, label="Second private label", per_call=20, daily=300, total=4000)
    third, _ = await issue(client, owner_key, label="Unused key")

    async with sessionmaker() as session:
        one = await session.get(AgentBudgetKey, uuid.UUID(first_id))
        two = await session.get(AgentBudgetKey, uuid.UUID(second_id))
        owner = await session.get(Merchant, owner_id)
        assert one is not None and two is not None and owner is not None
        one.spent_today_sompi, one.spent_total_sompi = 30, 70
        one.spent_today_date = "2026-12-30"
        two.spent_today_sompi, two.spent_total_sompi = 80, 900
        two.spent_today_date = "2026-12-30"
        private_values = [
            str(owner.id),
            str(owner.email),
            str(owner.kaspa_address),
            owner.display_name,
            owner_key,
            first,
            second,
            first_id,
            second_id,
            one.key_hash,
            two.key_hash,
            one.label,
            two.label,
        ]
        await session.commit()

    # Query parameters cannot select another key or owner.
    a = await client.get(PATH, headers={HEADER: first}, params={"key_id": second_id, "merchant_id": str(owner_id)})
    b = await client.get(PATH, headers={HEADER: second})
    c = await client.get(PATH, headers={HEADER: third})
    assert a.status_code == b.status_code == c.status_code == 200
    assert a.json() == {
        "asset": "KAS",
        "max_per_call_sompi": 10,
        "daily_limit_sompi": 100,
        "total_limit_sompi": 1000,
        "spent_today_sompi": 30,
        "spent_total_sompi": 70,
        "expires_at": expiry.isoformat(),
        "status": "active",
    }
    assert b.json() == {
        "asset": "KAS",
        "max_per_call_sompi": 20,
        "daily_limit_sompi": 300,
        "total_limit_sompi": 4000,
        "spent_today_sompi": 80,
        "spent_total_sompi": 900,
        "expires_at": None,
        "status": "active",
    }
    assert c.json()["spent_today_sompi"] == 0 and c.json()["spent_total_sompi"] == 0
    for response in (a, b, c):
        assert response.headers["cache-control"] == "no-store"
        for value in private_values:
            assert value not in response.text
        for name in (
            "max_per_call_sompi",
            "daily_limit_sompi",
            "total_limit_sompi",
            "spent_today_sompi",
            "spent_total_sompi",
        ):
            assert type(response.json()[name]) is int


def assert_denied(response: httpx.Response, code: str) -> None:
    assert response.status_code == 401, response.text
    body = response.json()
    assert set(body) == {"error", "code", "message"}
    assert body["error"] == body["code"] == code
    assert response.headers["cache-control"] == "no-store"


async def test_missing_and_invalid_keys_are_rejected(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, owner_key = await _make_account(sessionmaker)
    key, _ = await issue(client, owner_key)
    assert_denied(await client.get(PATH), "invalid_agent_key")
    for value in ("", "malformed", "kgb_unknown", owner_key):
        assert_denied(await client.get(PATH, headers={HEADER: value}), "invalid_agent_key")
    assert_denied(await client.get(PATH, headers=bearer(key)), "invalid_agent_key")
    assert_denied(await client.get(PATH, params={"key": key}), "invalid_agent_key")
    duplicate = await client.get(PATH, headers=[(HEADER, key), (HEADER, key)])
    assert_denied(duplicate, "invalid_agent_key")


async def test_revoked_and_expired_keys_are_rejected_without_limits(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owner_key = await _make_account(sessionmaker)
    revoked, revoked_id = await issue(client, owner_key)
    expired, expired_id = await issue(client, owner_key)
    stored_expired, stored_id = await issue(client, owner_key)
    response = await client.post(f"/api/agent-budgets/keys/{revoked_id}/revoke", headers=bearer(owner_key))
    assert response.status_code == 200
    async with sessionmaker() as session:
        row = await session.get(AgentBudgetKey, uuid.UUID(expired_id))
        stored = await session.get(AgentBudgetKey, uuid.UUID(stored_id))
        assert row is not None and stored is not None
        row.expires_at = NOW + timedelta(days=1)
        stored.status = "expired"
        await session.commit()

    monkeypatch.setattr(agent_budgets, "_now", lambda: NOW)
    assert (await client.get(PATH, headers={HEADER: expired})).status_code == 200
    assert_denied(await client.get(PATH, headers={HEADER: revoked}), "agent_key_revoked")
    assert_denied(await client.get(PATH, headers={HEADER: stored_expired}), "agent_key_expired")
    monkeypatch.setattr(agent_budgets, "_now", lambda: NOW + timedelta(days=1))
    assert_denied(await client.get(PATH, headers={HEADER: expired}), "agent_key_expired")
    monkeypatch.setattr(agent_budgets, "_now", lambda: NOW + timedelta(days=2))
    assert_denied(await client.get(PATH, headers={HEADER: expired}), "agent_key_expired")


async def test_inactive_owner_key_is_rejected(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    owner_id, owner_key = await _make_account(sessionmaker)
    key, _ = await issue(client, owner_key)
    async with sessionmaker() as session:
        owner = await session.get(Merchant, owner_id)
        assert owner is not None
        owner.is_active = False
        await session.commit()
    assert_denied(await client.get(PATH, headers={HEADER: key}), "invalid_agent_key")


async def test_spent_today_resets_at_utc_midnight(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owner_key = await _make_account(sessionmaker)
    monkeypatch.setattr(agent_budgets, "_now", lambda: NOW)
    key, key_id = await issue(client, owner_key)
    async with sessionmaker() as session:
        row = await session.get(AgentBudgetKey, uuid.UUID(key_id))
        assert row is not None
        row.spent_today_sompi = 40
        row.spent_total_sompi = 90
        row.spent_today_date = "2026-12-30"
        await session.commit()

    before = await client.get(PATH, headers={HEADER: key})
    assert before.status_code == 200
    assert (before.json()["spent_today_sompi"], before.json()["spent_total_sompi"]) == (40, 90)

    monkeypatch.setattr(agent_budgets, "_now", lambda: NOW + timedelta(seconds=1))
    after = await client.get(PATH, headers={HEADER: key})
    assert after.status_code == 200
    assert (after.json()["spent_today_sompi"], after.json()["spent_total_sompi"]) == (0, 90)


async def test_self_limits_are_rate_limited_per_key(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, owner_key = await _make_account(sessionmaker)
    first, _ = await issue(client, owner_key)
    second, _ = await issue(client, owner_key)
    settings = get_settings()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "rl_receipt_lookup_per_minute", 1)

    assert (await client.get(PATH, headers={HEADER: first})).status_code == 200
    limited = await client.get(PATH, headers={HEADER: first})
    assert limited.status_code == 429
    assert limited.headers["cache-control"] == "no-store"
    assert "retry-after" in limited.headers
    assert (await client.get(PATH, headers={HEADER: second})).status_code == 200
