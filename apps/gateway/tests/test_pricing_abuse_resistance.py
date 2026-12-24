"""Comprehensive tests for Pricing Abuse Resistance (Phase 1):
price history, spike warnings, cooldown 429, buyer price pinning 409/400,
directory + kasrelay.json 7-field transparency contract, receipt-backed POST /v1/disputes,
sybil resistance, automatic circuit breaker 503 + auto-recovery, and SlashingHook protocol.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models import Endpoint, EndpointPriceHistory, Settlement, SettlementStatus
from app.pricing_abuse import (
    HEADER_EXPECTED_PRICE_SOMPI,
    HEADER_MAX_DRIFT_BPS,
    HEADER_MAX_PRICE_SOMPI,
    NoOpSlashingHook,
    SlashingHook,
    SlashingHookResult,
    VerifiedDisputeEvent,
    compute_pct_change_bps,
    is_price_spike,
)
from app.receipts import sign_receipt
from tests.conftest import MERCHANT_ADDRESS, PRICE_SOMPI, Seed, bearer

TEST_RECEIPT_KEY = "11" * 32
TRANSPARENCY_FIELDS = (
    "price_updated_at",
    "previous_price_sompi",
    "price_spike_warning",
    "circuit_broken",
    "circuit_broken_until",
    "reputation_score",
    "dispute_count_30d",
)


def _enable_receipt_signing(monkeypatch: pytest.MonkeyPatch, key_hex: str = TEST_RECEIPT_KEY) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "receipt_signing_key", SecretStr(key_hex))


async def _seed_settlement(
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    *,
    tx_id: str,
    payer_address: str | None,
) -> None:
    async with sessionmaker() as s:
        s.add(
            Settlement(
                id=uuid.uuid4(),
                tx_id=tx_id,
                endpoint_id=seeded.endpoint_id,
                merchant_id=seeded.merchant_id,
                network=get_settings().kaspa_network,
                payment_scheme="kaspa-exact-v1",
                payer_address=payer_address,
                merchant_address=MERCHANT_ADDRESS,
                treasury_address=get_settings().kasgate_treasury_address,
                amount_sompi=PRICE_SOMPI,
                merchant_amount_sompi=PRICE_SOMPI - 30_000_000,
                fee_amount_sompi=30_000_000,
                status=SettlementStatus.SETTLED,
                request_method="GET",
                request_path="/p/weather",
                payment_nonce=tx_id[-32:],
            )
        )
        await s.commit()


# ---------------------------------------------------------------- 1. Integer math & spike detection


def test_integer_pct_change_bps_and_spike_threshold() -> None:
    assert compute_pct_change_bps(100_000_000, 150_000_000) == 5000
    assert compute_pct_change_bps(100_000_000, 200_000_000) == 10000
    assert compute_pct_change_bps(200_000_000, 100_000_000) == -5000
    assert is_price_spike(100_000_000, 150_000_000, 5000) is True
    assert is_price_spike(100_000_000, 149_999_999, 5000) is False
    assert is_price_spike(200_000_000, 100_000_000, 5000) is False


# ---------------------------------------------------------------- 2. Price history, spike warning, cooldown 429


async def test_price_hike_records_history_flags_spike_and_blocks_rapid_second_hike_429(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "price_change_cooldown_seconds", 600)
    monkeypatch.setattr(settings, "price_spike_threshold_bps", 5000)
    monkeypatch.setattr(settings, "price_spike_max_hikes_in_cooldown", 1)

    # First hike: 20 KAS -> 40 KAS (+100% -> spike_flagged = True)
    r1 = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"price_sompi": PRICE_SOMPI * 2},
        headers=bearer(seeded.api_key),
    )
    assert r1.status_code == 200

    async with sessionmaker() as s:
        ep = await s.get(Endpoint, seeded.endpoint_id)
        assert ep is not None
        assert ep.previous_price_sompi == PRICE_SOMPI
        assert ep.price_updated_at is not None
        assert ep.price_spike_warning is True
        rows = (
            (
                await s.execute(
                    select(EndpointPriceHistory).where(EndpointPriceHistory.endpoint_id == seeded.endpoint_id)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].old_price_sompi == PRICE_SOMPI
        assert rows[0].new_price_sompi == PRICE_SOMPI * 2
        assert rows[0].pct_change_bps == 10000
        assert rows[0].spike_flagged is True

    # Rapid second hike inside cooldown -> HTTP 429 price_change_cooldown
    r2 = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"price_sompi": PRICE_SOMPI * 3},
        headers=bearer(seeded.api_key),
    )
    assert r2.status_code == 429
    body = r2.json()
    assert body["code"] == "price_change_cooldown"
    assert int(r2.headers["Retry-After"]) >= 1

    # Price decrease IS allowed during cooldown and clears price_spike_warning
    r3 = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"price_sompi": PRICE_SOMPI},
        headers=bearer(seeded.api_key),
    )
    assert r3.status_code == 200
    async with sessionmaker() as s:
        ep = await s.get(Endpoint, seeded.endpoint_id)
        assert ep is not None
        assert ep.price_spike_warning is False
        assert ep.previous_price_sompi == PRICE_SOMPI * 2


# ---------------------------------------------------------------- 3. Buyer expected-price pinning


async def test_proxy_price_pinning_exact_drift_max_and_fail_closed_errors(
    client: httpx.AsyncClient,
    seeded: Seed,
) -> None:
    # Seeded endpoint price is PRICE_SOMPI (2_000_000_000 sompi = 20 KAS).
    # Exact pin matches -> proceeds to normal 402 challenge.
    ok_exact = await client.get(
        f"/p/{seeded.slug}",
        headers={HEADER_EXPECTED_PRICE_SOMPI: str(PRICE_SOMPI)},
    )
    assert ok_exact.status_code == 402

    # Exact pin too low -> 409 price_drift_exceeded BEFORE 402.
    drift_exact = await client.get(
        f"/p/{seeded.slug}",
        headers={HEADER_EXPECTED_PRICE_SOMPI: str(PRICE_SOMPI - 1)},
    )
    assert drift_exact.status_code == 409
    d = drift_exact.json()
    assert d["code"] == "price_drift_exceeded"
    assert d["quoted_price_sompi"] == PRICE_SOMPI
    assert d["expected_price_sompi"] == PRICE_SOMPI - 1
    assert d["max_allowed_price_sompi"] == PRICE_SOMPI - 1

    # Drift bps allows +10% (1_900_000_000 * 11000 // 10000 = 2_090_000_000 >= 2_000_000_000) -> 402.
    ok_drift = await client.get(
        f"/p/{seeded.slug}",
        headers={
            HEADER_EXPECTED_PRICE_SOMPI: "1900000000",
            HEADER_MAX_DRIFT_BPS: "1000",
        },
    )
    assert ok_drift.status_code == 402

    # Max price ceiling overrides drift ceiling: min(2.09B, 1.95B) = 1.95B < 2.0B -> 409.
    drift_cap = await client.get(
        f"/p/{seeded.slug}",
        headers={
            HEADER_EXPECTED_PRICE_SOMPI: "1900000000",
            HEADER_MAX_DRIFT_BPS: "1000",
            HEADER_MAX_PRICE_SOMPI: "1950000000",
        },
    )
    assert drift_cap.status_code == 409
    assert drift_cap.json()["max_allowed_price_sompi"] == 1_950_000_000

    # Malformed header values -> fail closed HTTP 400 invalid_price_pin.
    for bad_headers in (
        {HEADER_EXPECTED_PRICE_SOMPI: "0"},
        {HEADER_EXPECTED_PRICE_SOMPI: "-100"},
        {HEADER_EXPECTED_PRICE_SOMPI: "100.5"},
        {HEADER_EXPECTED_PRICE_SOMPI: "true"},
        {HEADER_EXPECTED_PRICE_SOMPI: " 2000000000 "},
        {HEADER_MAX_PRICE_SOMPI: "0"},
        {HEADER_MAX_DRIFT_BPS: "500"},
        {HEADER_EXPECTED_PRICE_SOMPI: "2000000000", HEADER_MAX_DRIFT_BPS: "-1"},
        {HEADER_EXPECTED_PRICE_SOMPI: "2000000000", HEADER_MAX_DRIFT_BPS: "999999"},
    ):
        res = await client.get(f"/p/{seeded.slug}", headers=bad_headers)
        assert res.status_code == 400, f"expected 400 for {bad_headers}, got {res.status_code}"
        assert res.json()["code"] == "invalid_price_pin"


# ---------------------------------------------------------------- 4. Directory + /.well-known/kasrelay.json 7 fields


async def test_directory_and_kasrelay_manifest_expose_all_7_transparency_fields(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    async with sessionmaker() as s:
        await s.execute(
            update(Endpoint)
            .where(Endpoint.id == seeded.endpoint_id)
            .values(is_public_listed=True, agent_roles=["kaspa-node"])
        )
        await s.commit()

    # Trigger a spike hike so price_updated_at, previous_price_sompi, and price_spike_warning are populated.
    r = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"price_sompi": PRICE_SOMPI * 2},
        headers=bearer(seeded.api_key),
    )
    assert r.status_code == 200

    dir_res = await client.get("/v1/directory")
    assert dir_res.status_code == 200
    dir_item = next(e for e in dir_res.json()["endpoints"] if e["slug"] == seeded.slug)
    for field in TRANSPARENCY_FIELDS:
        assert field in dir_item, f"missing {field} in /v1/directory"
    assert dir_item["previous_price_sompi"] == PRICE_SOMPI
    assert dir_item["price_spike_warning"] is True
    assert dir_item["circuit_broken"] is False
    assert dir_item["circuit_broken_until"] is None
    assert dir_item["reputation_score"] == 100
    assert dir_item["dispute_count_30d"] == 0
    assert isinstance(dir_item["price_updated_at"], str) and dir_item["price_updated_at"].endswith("Z")

    kr_res = await client.get("/.well-known/kasrelay.json")
    assert kr_res.status_code == 200
    kr_item = next(n for n in kr_res.json()["nodes"] if n["slug"] == seeded.slug)
    for field in TRANSPARENCY_FIELDS:
        assert field in kr_item, f"missing {field} in /.well-known/kasrelay.json"
        assert kr_item[field] == dir_item[field]


# ---------------------------------------------------------------- 5. Receipt-backed disputes and circuit breaker


async def test_disputes_verification_replay_sybil_resistance_circuit_breaker_and_slashing_hook(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_receipt_signing(monkeypatch, TEST_RECEIPT_KEY)
    settings = get_settings()
    monkeypatch.setattr(settings, "dispute_reputation_penalty", 10)
    monkeypatch.setattr(settings, "dispute_circuit_breaker_min_payers", 3)
    monkeypatch.setattr(settings, "dispute_circuit_breaker_window_seconds", 86400)
    monkeypatch.setattr(settings, "dispute_circuit_breaker_duration_seconds", 3600)

    # Install a spy SlashingHook implementing the non-custodial SlashingHook Protocol.
    events: list[VerifiedDisputeEvent] = []

    class SpySlashingHook:
        async def on_verified_dispute(self, event: VerifiedDisputeEvent) -> SlashingHookResult:
            events.append(event)
            return SlashingHookResult(handled=True, action="spy_logged", slashed_sompi=0)

    assert isinstance(NoOpSlashingHook(), SlashingHook)
    assert isinstance(SpySlashingHook(), SlashingHook)
    client._transport.app.state.slashing_hook = SpySlashingHook()  # type: ignore[attr-defined]

    req_hash = hashlib.sha256(b"req").hexdigest()
    resp_hash = hashlib.sha256(b"resp").hexdigest()

    def make_signed_receipt(txid: str) -> dict[str, Any]:
        rec = sign_receipt(
            settings,
            endpoint_slug=seeded.slug,
            request_sha256=req_hash,
            response_sha256=resp_hash,
            response_status=200,
            txid=txid,
            version=2,
        )
        assert rec is not None
        return rec

    # Tampered receipt -> 400 invalid_receipt_signature
    tx_bad = "a" * 64
    tampered = make_signed_receipt(tx_bad)
    tampered["response_sha256"] = "b" * 64
    bad_res = await client.post("/v1/disputes", json={"receipt": tampered, "reason": "malformed_response"})
    assert bad_res.status_code == 400
    assert bad_res.json()["code"] == "invalid_receipt_signature"

    # Sybil test: ONE payer submits 3 distinct settled receipts -> MUST NOT trigger 3-distinct-payer circuit breaker!
    sybil_payer = "kaspatest:qqsybilpayer00000000000000000000000000000000000000000000000000"
    for i in range(3):
        txid = f"{i + 1:064x}"
        await _seed_settlement(sessionmaker, seeded, tx_id=txid, payer_address=sybil_payer)
        rec = make_signed_receipt(txid)
        res = await client.post(
            "/v1/disputes",
            json={"receipt": rec, "reason": "schema_violation", "details": f"attempt {i}"},
        )
        assert res.status_code == 201
        data = res.json()
        assert data["circuit_broken"] is False
        assert data["distinct_payers_in_window"] == 1
        assert data["reputation_score"] == 100 - 10 * (i + 1)

        # Replay of same receipt -> 409 dispute_already_filed
        dup = await client.post("/v1/disputes", json={"receipt": rec, "reason": "schema_violation"})
        assert dup.status_code == 409
        assert dup.json()["code"] == "dispute_already_filed"

    # Proxy is still NOT circuit-broken (returns 402).
    assert (await client.get(f"/p/{seeded.slug}")).status_code == 402

    # Two MORE distinct payers file verified disputes -> reaches 3 distinct payers -> circuit break activates!
    for idx, payer_addr in enumerate(
        (
            "kaspatest:qqpayer2000000000000000000000000000000000000000000000000000000",
            "kaspatest:qqpayer3000000000000000000000000000000000000000000000000000000",
        ),
        start=2,
    ):
        txid = f"{idx + 100:064x}"
        await _seed_settlement(sessionmaker, seeded, tx_id=txid, payer_address=payer_addr)
        rec = make_signed_receipt(txid)
        res = await client.post("/v1/disputes", json={"receipt": rec, "reason": "price_bait_and_switch"})
        assert res.status_code == 201
        data = res.json()
        assert data["distinct_payers_in_window"] == idx
        if idx < 3:
            assert data["circuit_broken"] is False
        else:
            assert data["circuit_broken"] is True
            assert data["circuit_broken_until"] is not None

    assert len(events) == 5
    assert events[-1].circuit_broken is True

    # Proxy now fails closed BEFORE 402 with HTTP 503 endpoint_circuit_broken!
    blocked = await client.get(f"/p/{seeded.slug}")
    assert blocked.status_code == 503
    b = blocked.json()
    assert b["code"] == "endpoint_circuit_broken"
    assert b["circuit_broken_until"] is not None
    assert int(blocked.headers["Retry-After"]) >= 1

    # Auto-recovery once circuit_broken_until is in the past!
    async with sessionmaker() as s:
        await s.execute(
            update(Endpoint)
            .where(Endpoint.id == seeded.endpoint_id)
            .values(circuit_broken_until=datetime.now(UTC) - timedelta(seconds=5))
        )
        await s.commit()
    recovered = await client.get(f"/p/{seeded.slug}")
    assert recovered.status_code == 402


# ---------------------------------------------------------------- 6. Round 2 regressions

import asyncio

from sqlalchemy import event

from app.pricing_abuse import usd_micros_to_effective_sompi

USD_RATE = __import__("decimal").Decimal("0.12500000")


async def _endpoint_state(
    sessionmaker: async_sessionmaker[AsyncSession], endpoint_id: uuid.UUID
) -> tuple[Endpoint, list[EndpointPriceHistory]]:
    async with sessionmaker() as s:
        ep = await s.get(Endpoint, endpoint_id)
        assert ep is not None
        rows = list(
            (
                await s.execute(
                    select(EndpointPriceHistory)
                    .where(EndpointPriceHistory.endpoint_id == endpoint_id)
                    .order_by(EndpointPriceHistory.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        s.expunge_all()
        return ep, rows


def _cooldown_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "price_change_cooldown_seconds", 600)
    monkeypatch.setattr(settings, "price_spike_threshold_bps", 5000)
    monkeypatch.setattr(settings, "price_spike_max_hikes_in_cooldown", 1)


async def test_one_sompi_cut_after_spike_keeps_warning_and_prespike_baseline(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cooldown_settings(monkeypatch)
    base = 100_000_000
    async with sessionmaker() as s:
        await s.execute(update(Endpoint).where(Endpoint.id == seeded.endpoint_id).values(price_sompi=base))
        await s.commit()
    auth = bearer(seeded.api_key)
    url = f"/v1/endpoints/{seeded.endpoint_id}"

    assert (await client.patch(url, json={"price_sompi": 200_000_000}, headers=auth)).status_code == 200
    ep, _ = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.price_spike_warning is True and ep.previous_price_sompi == base

    # 1 sompi cut: still far above the 150M spike threshold, so the warning and the 100M baseline survive.
    assert (await client.patch(url, json={"price_sompi": 199_999_999}, headers=auth)).status_code == 200
    ep, rows = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.price_sompi == 199_999_999
    assert ep.price_spike_warning is True
    assert ep.previous_price_sompi == base
    assert len(rows) == 2 and rows[1].spike_flagged is False

    # A second tiny cut keeps it too, and the baseline is not replaced by the spiked price.
    assert (await client.patch(url, json={"price_sompi": 199_999_998}, headers=auth)).status_code == 200
    ep, _ = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.price_spike_warning is True and ep.previous_price_sompi == base

    # Exactly at the threshold (150M) still counts as spiked.
    assert (await client.patch(url, json={"price_sompi": 150_000_000}, headers=auth)).status_code == 200
    ep, _ = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.price_spike_warning is True and ep.previous_price_sompi == base

    # Dropping strictly below the threshold clears the warning.
    assert (await client.patch(url, json={"price_sompi": 140_000_000}, headers=auth)).status_code == 200
    ep, _ = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.price_spike_warning is False
    assert ep.previous_price_sompi == 150_000_000


async def test_spike_warning_expires_with_cooldown_window(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cooldown_settings(monkeypatch)
    auth = bearer(seeded.api_key)
    url = f"/v1/endpoints/{seeded.endpoint_id}"
    assert (await client.patch(url, json={"price_sompi": PRICE_SOMPI * 2}, headers=auth)).status_code == 200
    async with sessionmaker() as s:
        await s.execute(
            update(EndpointPriceHistory)
            .where(EndpointPriceHistory.endpoint_id == seeded.endpoint_id)
            .values(created_at=datetime.now(UTC) - timedelta(seconds=1200))
        )
        await s.commit()
    assert (await client.patch(url, json={"price_sompi": PRICE_SOMPI * 2 - 1}, headers=auth)).status_code == 200
    ep, _ = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.price_spike_warning is False
    assert ep.previous_price_sompi == PRICE_SOMPI * 2


async def _create_usd_endpoint(client: httpx.AsyncClient, seeded: Seed, micros: int, slug: str) -> str:
    res = await client.post(
        "/v1/endpoints",
        json={
            "name": "USD Feed",
            "slug": slug,
            "upstream_url": "https://feeds.example.com/usd",
            "price_currency": "USD",
            "price_usd_micros": micros,
            "allowed_methods": ["GET"],
        },
        headers=bearer(seeded.api_key),
    )
    assert res.status_code == 201, res.text
    return str(res.json()["id"])


async def test_usd_endpoint_spike_cooldown_history_and_one_micro_cut(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cooldown_settings(monkeypatch)
    endpoint_id = uuid.UUID(await _create_usd_endpoint(client, seeded, 1_000_000, "usd-spike"))
    auth = bearer(seeded.api_key)
    url = f"/v1/endpoints/{endpoint_id}"
    one_usd = usd_micros_to_effective_sompi(1_000_000, USD_RATE)
    two_usd = usd_micros_to_effective_sompi(2_000_000, USD_RATE)

    hike = await client.patch(url, json={"price_usd_micros": 2_000_000}, headers=auth)
    assert hike.status_code == 200, hike.text
    ep, rows = await _endpoint_state(sessionmaker, endpoint_id)
    assert ep.price_spike_warning is True
    assert ep.previous_price_sompi == one_usd
    assert ep.price_updated_at is not None
    assert len(rows) == 1
    assert (rows[0].old_price_sompi, rows[0].new_price_sompi) == (one_usd, two_usd)
    assert rows[0].pct_change_bps == 10000 and rows[0].spike_flagged is True

    second = await client.patch(url, json={"price_usd_micros": 3_000_000}, headers=auth)
    assert second.status_code == 429, second.text
    assert second.json()["code"] == "price_change_cooldown"
    ep, rows = await _endpoint_state(sessionmaker, endpoint_id)
    assert ep.price_usd_micros == 2_000_000 and len(rows) == 1

    cut = await client.patch(url, json={"price_usd_micros": 1_999_999}, headers=auth)
    assert cut.status_code == 200, cut.text
    ep, rows = await _endpoint_state(sessionmaker, endpoint_id)
    assert ep.price_spike_warning is True
    assert ep.previous_price_sompi == one_usd
    assert len(rows) == 2

    clear = await client.patch(url, json={"price_usd_micros": 1_400_000}, headers=auth)
    assert clear.status_code == 200, clear.text
    ep, _ = await _endpoint_state(sessionmaker, endpoint_id)
    assert ep.price_spike_warning is False


async def test_kas_to_usd_switch_raising_effective_price_is_guarded(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _cooldown_settings(monkeypatch)
    auth = bearer(seeded.api_key)
    url = f"/v1/endpoints/{seeded.endpoint_id}"
    # 20 KAS -> $5.00 at 0.125 USD/KAS = 40 KAS effective (+100%).
    switch = await client.patch(url, json={"price_currency": "USD", "price_usd_micros": 5_000_000}, headers=auth)
    assert switch.status_code == 200, switch.text
    five_usd = usd_micros_to_effective_sompi(5_000_000, USD_RATE)
    assert five_usd == PRICE_SOMPI * 2
    ep, rows = await _endpoint_state(sessionmaker, endpoint_id=seeded.endpoint_id)
    assert ep.price_spike_warning is True
    assert ep.previous_price_sompi == PRICE_SOMPI
    assert len(rows) == 1
    assert (rows[0].old_price_sompi, rows[0].new_price_sompi) == (PRICE_SOMPI, five_usd)
    assert rows[0].spike_flagged is True

    again = await client.patch(url, json={"price_usd_micros": 8_000_000}, headers=auth)
    assert again.status_code == 429, again.text
    assert again.json()["code"] == "price_change_cooldown"

    # USD -> KAS switch that raises the effective price is also a hike and is blocked inside the cooldown.
    back = await client.patch(url, json={"price_currency": "KAS", "price_sompi": PRICE_SOMPI * 3}, headers=auth)
    assert back.status_code == 429, back.text


async def test_usd_price_change_fails_closed_when_oracle_is_down(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    stub_oracle: Any,
) -> None:
    endpoint_id = uuid.UUID(await _create_usd_endpoint(client, seeded, 1_000_000, "usd-oracle-down"))
    stub_oracle.rate = None
    res = await client.patch(
        f"/v1/endpoints/{endpoint_id}", json={"price_usd_micros": 2_000_000}, headers=bearer(seeded.api_key)
    )
    assert res.status_code == 503, res.text
    assert res.json()["code"] == "oracle_unavailable"
    ep, rows = await _endpoint_state(sessionmaker, endpoint_id)
    assert ep.price_usd_micros == 1_000_000 and rows == []


async def test_dispute_reputation_updates_lock_endpoint_row_and_never_lose_updates(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_receipt_signing(monkeypatch, TEST_RECEIPT_KEY)
    monkeypatch.setattr(get_settings(), "dispute_reputation_penalty", 10)
    settings = get_settings()
    req_hash = hashlib.sha256(b"req").hexdigest()
    resp_hash = hashlib.sha256(b"resp").hexdigest()

    def make_signed_receipt(txid: str) -> dict[str, Any]:
        rec = sign_receipt(
            settings,
            endpoint_slug=seeded.slug,
            request_sha256=req_hash,
            response_sha256=resp_hash,
            response_status=200,
            txid=txid,
            version=2,
        )
        assert rec is not None
        return rec

    receipts = []
    for i in range(4):
        txid = f"{i + 500:064x}"
        await _seed_settlement(
            sessionmaker,
            seeded,
            tx_id=txid,
            payer_address=f"kaspatest:qqlockpayer{i}" + "0" * (50 - len(str(i))),
        )
        receipts.append(make_signed_receipt(txid))

    statements: list[str] = []
    engine = sessionmaker.kw["bind"].sync_engine

    def _capture(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        results = await asyncio.gather(
            *(client.post("/v1/disputes", json={"receipt": rec, "reason": "schema_violation"}) for rec in receipts[:3])
        )
        patch = await client.patch(
            f"/v1/endpoints/{seeded.endpoint_id}",
            json={"price_sompi": PRICE_SOMPI + 1},
            headers=bearer(seeded.api_key),
        )
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    assert [r.status_code for r in results] == [201, 201, 201], [r.text for r in results]
    assert patch.status_code == 200, patch.text
    locked = [s for s in statements if "FOR UPDATE" in s.upper() and "endpoints" in s.lower()]
    assert len(locked) >= 4, statements

    seq = await client.post("/v1/disputes", json={"receipt": receipts[3], "reason": "sla_timeout"})
    assert seq.status_code == 201
    ep, _ = await _endpoint_state(sessionmaker, seeded.endpoint_id)
    assert ep.reputation_score == 60
