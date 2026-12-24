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
