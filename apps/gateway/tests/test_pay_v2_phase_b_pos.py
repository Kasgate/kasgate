"""KasGate Pay v2 Phase B: Counter-Mode POS (/v1/pos/*), staff PIN isolation, and 403 privilege-escalation gate."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import pos_routes
from app.models import Merchant, PayOrder, PosStaffPin, StablecoinSettlement
from app.pos_routes import POS_PIN_MAX_ACTIVE, POS_UNLOCK_MAX_FAILS, hash_pos_pin, verify_pos_pin
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, bearer, seed_endpoint
from tests.test_pay_checkout import PayHarness, pay  # noqa: F401


async def _merchant(
    maker: async_sessionmaker[AsyncSession], slug: str, address: str = MERCHANT_ADDRESS
) -> tuple[str, dict[str, str]]:
    seed = await seed_endpoint(maker, slug=slug, address=address)
    return str(seed.merchant_id), bearer(seed.api_key)


async def _create_pin(
    pay: PayHarness, auth: dict[str, str], label: str = "Front Counter", pin: str = "7391"
) -> dict[str, Any]:
    response = await pay.client.post("/v1/pos/pins", json={"label": label, "pin": pin}, headers=auth)
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


async def _unlock(pay: PayHarness, merchant_id: str, pin: str = "7391") -> dict[str, Any]:
    response = await pay.client.post("/v1/pos/unlock", json={"merchant_id": merchant_id, "pin": pin})
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


# ---------------------------------------------------------------- Owner PIN CRUD & validation


async def test_pin_crud_hashing_and_merchant_isolation(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-crud")
    _, other_auth = await _merchant(sessionmaker, "pos-crud-other", OTHER_ADDRESS)

    created = await _create_pin(pay, auth, label="  Register 1  ", pin="7391")
    assert created["label"] == "Register 1"
    assert created["is_active"] is True
    assert created["last_used_at"] is None
    assert "pin" not in created and "pin_hash" not in created

    # DB must store salted scrypt hash, never plaintext
    async with sessionmaker() as db:
        row = await db.get(PosStaffPin, uuid.UUID(created["id"]))
        assert row is not None
        assert row.pin_hash.startswith("scrypt$")
        assert "7391" not in row.pin_hash

    # Duplicate active PIN for same merchant is rejected
    dup = await pay.client.post("/v1/pos/pins", json={"label": "Register 2", "pin": "7391"}, headers=auth)
    assert (dup.status_code, dup.json()["error"]) == (409, "pos_pin_already_exists")

    # List is strictly scoped to merchant
    listed = (await pay.client.get("/v1/pos/pins", headers=auth)).json()
    assert len(listed["pins"]) == 1 and listed["pins"][0]["id"] == created["id"]
    assert (await pay.client.get("/v1/pos/pins", headers=other_auth)).json()["pins"] == []

    # Cross-merchant delete returns 404
    cross_del = await pay.client.delete(f"/v1/pos/pins/{created['id']}", headers=other_auth)
    assert cross_del.status_code == 404

    # Invalid UUID returns 404
    assert (await pay.client.delete("/v1/pos/pins/not-a-uuid", headers=auth)).status_code == 404

    # Owner delete deactivates the PIN
    deleted = await pay.client.delete(f"/v1/pos/pins/{created['id']}", headers=auth)
    assert deleted.status_code == 200 and deleted.json()["is_active"] is False

    # Unauthenticated CRUD is 401
    assert (await pay.client.get("/v1/pos/pins")).status_code == 401
    assert (await pay.client.post("/v1/pos/pins", json={"label": "x", "pin": "7391"})).status_code == 401
    _ = mid


@pytest.mark.parametrize(
    ("bad_pin", "expected_code"),
    [
        ("123", "invalid_pin"),
        ("123456789", "invalid_pin"),
        ("12ab", "invalid_pin"),
        ("7391 ", "invalid_pin"),
        ("0000", "weak_pin"),
        ("111111", "weak_pin"),
        ("99999999", "weak_pin"),
        ("1234", "weak_pin"),
        ("4321", "weak_pin"),
        ("123456", "weak_pin"),
        ("987654", "weak_pin"),
        ("7890", "weak_pin"),
        ("1212", "weak_pin"),
        ("6969", "weak_pin"),
        ("1122", "weak_pin"),
        ("2025", "weak_pin"),
        ("2580", "weak_pin"),
    ],
)
async def test_pin_rejects_weak_and_invalid_pins(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], bad_pin: str, expected_code: str
) -> None:
    _, auth = await _merchant(sessionmaker, f"pos-weak-{uuid.uuid4().hex[:8]}")
    response = await pay.client.post("/v1/pos/pins", json={"label": "Cashier", "pin": bad_pin}, headers=auth)
    assert (response.status_code, response.json()["error"]) == (422, expected_code)


async def test_pin_active_cap_enforced(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-cap")
    async with sessionmaker() as db:
        dummy_hash = hash_pos_pin("84920")
        for i in range(POS_PIN_MAX_ACTIVE):
            db.add(
                PosStaffPin(
                    merchant_id=uuid.UUID(mid),
                    label=f"Staff {i}",
                    pin_hash=dummy_hash,
                    pin_lookup_hash=f"{i:064x}",
                    is_active=True,
                )
            )
        await db.commit()

    over = await pay.client.post("/v1/pos/pins", json={"label": "Overflow", "pin": "7391"}, headers=auth)
    assert (over.status_code, over.json()["error"]) == (409, "pos_pin_limit_reached")


# ---------------------------------------------------------------- Unlock, brute-force rate limit, lock, revocation


async def test_unlock_lock_and_pin_delete_revokes_all_active_tokens(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-unlock")
    pin = await _create_pin(pay, auth, label="Barista", pin="8462")

    # Unlock twice with the same PIN -> two distinct active tokens
    u1 = await _unlock(pay, mid, "8462")
    u2 = await _unlock(pay, mid, "8462")
    assert u1["pos_token"].startswith("kgpos_")
    assert u2["pos_token"].startswith("kgpos_")
    assert u1["pos_token"] != u2["pos_token"]
    assert u1["merchant_id"] == mid
    assert u1["pin_label"] == "Barista"
    assert u1["default_settlement_asset"] == "KAS"
    assert u1["supported_assets"] == ["KAS"]

    # last_used_at was updated
    listed = (await pay.client.get("/v1/pos/pins", headers=auth)).json()
    assert listed["pins"][0]["last_used_at"] is not None

    # Both tokens work on GET /v1/pos/receipts/today
    assert (await pay.client.get("/v1/pos/receipts/today", headers=bearer(u1["pos_token"]))).status_code == 200
    assert (
        await pay.client.get("/v1/pos/receipts/today", headers={"X-KasGate-POS-Token": u2["pos_token"]})
    ).status_code == 200

    # Lock u1 -> u1 is immediately revoked, u2 still works
    locked = await pay.client.post("/v1/pos/lock", headers=bearer(u1["pos_token"]))
    assert locked.status_code == 200 and locked.json() == {"locked": True}
    assert (await pay.client.get("/v1/pos/receipts/today", headers=bearer(u1["pos_token"]))).status_code == 401
    assert (await pay.client.get("/v1/pos/receipts/today", headers=bearer(u2["pos_token"]))).status_code == 200

    # Issue a third token u3, then delete the PIN -> BOTH u2 and u3 are immediately revoked!
    u3 = await _unlock(pay, mid, "8462")
    deleted = await pay.client.delete(f"/v1/pos/pins/{pin['id']}", headers=auth)
    assert deleted.status_code == 200 and deleted.json()["is_active"] is False
    assert (await pay.client.get("/v1/pos/receipts/today", headers=bearer(u2["pos_token"]))).status_code == 401
    assert (await pay.client.get("/v1/pos/receipts/today", headers=bearer(u3["pos_token"]))).status_code == 401

    # Deactivated PIN cannot unlock anymore
    again = await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "8462"})
    assert (again.status_code, again.json()["error"]) == (401, "invalid_pos_credentials")


async def test_unlock_brute_force_rate_limit_and_no_merchant_leak(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-rl")
    await _create_pin(pay, auth, label="Counter", pin="9274")

    # Unknown merchant vs wrong PIN return identical 401 error
    unknown = await pay.client.post("/v1/pos/unlock", json={"merchant_id": str(uuid.uuid4()), "pin": "9274"})
    wrong = await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "1948"})
    assert unknown.status_code == 401 and wrong.status_code == 401
    assert unknown.json() == wrong.json()

    # 4 more wrong attempts (total 5) -> all 401
    for _ in range(POS_UNLOCK_MAX_FAILS - 1):
        res = await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "1948"})
        assert res.status_code == 401

    # 6th attempt -> 429 even with the correct PIN!
    blocked = await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "9274"})
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "rate_limited"
    assert "retry-after" in blocked.headers


async def test_unlock_supported_assets_excludes_retired_tron_rail(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-assets")
    await _create_pin(pay, auth, label="Counter", pin="6183")

    # Seed a retired tron:usdt settlement row -> USDT must NOT appear in supported_assets
    now = datetime.now(UTC)
    async with sessionmaker() as db:
        order_id = uuid.uuid4()
        db.add(
            PayOrder(
                id=order_id,
                session_id=f"pay_{uuid.uuid4().hex[:24]}",
                merchant_id=uuid.UUID(mid),
                status="settled",
                reconciliation_status="stablecoin_settled",
                merchant_authenticated=True,
                settlement_asset="USDT",
                settlement_chain="tron",
                rail="usdt:tron",
                settlement_address="T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb",
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("10.00"),
                gross_sompi=100_000_000,
                kas_usd_rate=Decimal("0.10"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=100_000_000,
                net_settlement_usd=Decimal("10.00"),
                receipt_id=f"rcpt_{uuid.uuid4().hex[:16]}",
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
                settled_at=now,
            )
        )
        await db.flush()
        db.add(
            StablecoinSettlement(
                id=uuid.uuid4(),
                pay_order_id=order_id,
                merchant_id=uuid.UUID(mid),
                network="kaspa:testnet-10",
                rail="tron:usdt",
                provider="mock",
                merchant_payout_usd=Decimal("10"),
                merchant_payout_address="T9yD14Nj9j7xAB4dbGeiX9h8unkKHxuWwb",
                buyer_refund_address=OTHER_ADDRESS,
                swap_deposit_address=MERCHANT_ADDRESS,
                treasury_address=MERCHANT_ADDRESS,
                swap_input_sompi=100_000_000,
                protocol_fee_sompi=0,
                total_buyer_sompi=100_000_000,
                oracle_kas_usd=Decimal("0.10"),
                oracle_sources_used=1,
                oracle_dispersion_bps=0,
                spread_bps=0,
                rate_id="seed",
                quote_expires_at=now + timedelta(minutes=15),
                swap_order_id="seed-" + uuid.uuid4().hex,
                created_at=now,
            )
        )
        await db.commit()

    unlocked = await _unlock(pay, mid, "6183")
    assert unlocked["supported_assets"] == ["KAS"]

    # Now seed a live bnb:usdt row -> USDT appears in supported_assets
    async with sessionmaker() as db:
        order_id2 = uuid.uuid4()
        db.add(
            PayOrder(
                id=order_id2,
                session_id=f"pay_{uuid.uuid4().hex[:24]}",
                merchant_id=uuid.UUID(mid),
                status="settled",
                reconciliation_status="stablecoin_settled",
                merchant_authenticated=True,
                settlement_asset="USDT",
                settlement_chain="bnb",
                rail="usdt:bnb",
                settlement_address="0x1111111111111111111111111111111111111111",
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("10.00"),
                gross_sompi=100_000_000,
                kas_usd_rate=Decimal("0.10"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=100_000_000,
                net_settlement_usd=Decimal("10.00"),
                receipt_id=f"rcpt_{uuid.uuid4().hex[:16]}",
                rate_locked_at=now - timedelta(hours=1),
                rate_expires_at=now,
                settled_at=now - timedelta(hours=1),
            )
        )
        await db.flush()
        db.add(
            StablecoinSettlement(
                id=uuid.uuid4(),
                pay_order_id=order_id2,
                merchant_id=uuid.UUID(mid),
                network="kaspa:testnet-10",
                rail="bnb:usdt",
                provider="mock",
                merchant_payout_usd=Decimal("10"),
                merchant_payout_address="0x1111111111111111111111111111111111111111",
                buyer_refund_address=OTHER_ADDRESS,
                swap_deposit_address=MERCHANT_ADDRESS,
                treasury_address=MERCHANT_ADDRESS,
                swap_input_sompi=100_000_000,
                protocol_fee_sompi=0,
                total_buyer_sompi=100_000_000,
                oracle_kas_usd=Decimal("0.10"),
                oracle_sources_used=1,
                oracle_dispersion_bps=0,
                spread_bps=0,
                rate_id="seed",
                quote_expires_at=now,
                swap_order_id="seed-" + uuid.uuid4().hex,
                created_at=now - timedelta(hours=1),
            )
        )
        await db.commit()

    unlocked2 = await _unlock(pay, mid, "6183")
    assert unlocked2["supported_assets"] == ["KAS", "USDT"]


# ---------------------------------------------------------------- Scoped charges & today's receipts


async def test_pos_charges_scoping_and_receipts_today(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid1, auth1 = await _merchant(sessionmaker, "pos-m1", MERCHANT_ADDRESS)
    mid2, auth2 = await _merchant(sessionmaker, "pos-m2", OTHER_ADDRESS)
    await _create_pin(pay, auth1, label="Counter 1", pin="5293")
    await _create_pin(pay, auth2, label="Counter 2", pin="4826")
    tok1 = (await _unlock(pay, mid1, "5293"))["pos_token"]
    tok2 = (await _unlock(pay, mid2, "4826"))["pos_token"]

    # Create a POS charge for merchant 1
    charge_res = await pay.client.post(
        "/v1/pos/charges",
        json={"fiat_amount": "5.00", "fiat_currency": "USD", "settlement_asset": "KAS", "item_label": "Iced Latte"},
        headers=bearer(tok1),
    )
    assert charge_res.status_code == 201, charge_res.text
    charge = charge_res.json()
    assert charge["merchant_id"] == mid1
    assert charge["item_name"] == "Iced Latte"
    assert charge["amount_usd"] == "5.00"
    assert charge["display_state"] == "ready_to_pay"
    assert charge["underpaid_sompi"] == 0
    assert isinstance(charge["quoted_sompi"], int) and charge["quoted_sompi"] > 0

    # Merchant 1 can poll its own charge; merchant 2 gets 404!
    got1 = await pay.client.get(f"/v1/pos/charges/{charge['session_id']}", headers=bearer(tok1))
    assert got1.status_code == 200 and got1.json()["session_id"] == charge["session_id"]
    got2 = await pay.client.get(f"/v1/pos/charges/{charge['session_id']}", headers=bearer(tok2))
    assert got2.status_code == 404

    # Settle the charge on-chain
    txid = pay.pay(charge, "pos-latte-1")
    confirm = await pay.confirm(charge["session_id"], {"txid": txid})
    assert confirm.status_code == 200, confirm.text

    # Seed a yesterday order for merchant 1 (must NOT appear in receipts/today)
    yesterday = datetime.now(UTC) - timedelta(days=1, hours=2)
    async with sessionmaker() as db:
        db.add(
            PayOrder(
                id=uuid.uuid4(),
                session_id=f"pay_{uuid.uuid4().hex[:24]}",
                merchant_id=uuid.UUID(mid1),
                order_id="pos-yesterday",
                status="settled",
                reconciliation_status="kas_confirmed",
                merchant_authenticated=True,
                settlement_asset="KAS",
                settlement_chain="kaspa",
                rail="kas:kaspa",
                settlement_address=MERCHANT_ADDRESS,
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("9.99"),
                gross_sompi=100_000_000,
                kas_usd_rate=Decimal("0.10"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=100_000_000,
                net_settlement_usd=Decimal("9.99"),
                receipt_id=f"rcpt_{uuid.uuid4().hex[:16]}",
                rate_locked_at=yesterday,
                rate_expires_at=yesterday + timedelta(minutes=15),
                settled_at=yesterday,
                created_at=yesterday,
                updated_at=yesterday,
            )
        )
        await db.commit()

    # Check receipts/today for merchant 1 and merchant 2
    r1 = (await pay.client.get("/v1/pos/receipts/today", headers=bearer(tok1))).json()
    r2 = (await pay.client.get("/v1/pos/receipts/today", headers=bearer(tok2))).json()
    assert len(r1["receipts"]) == 1
    assert r2["receipts"] == []

    rec = r1["receipts"][0]
    expected_keys = {
        "session_id",
        "order_id",
        "created_at",
        "confirmed_at",
        "amount_usd",
        "fiat_currency",
        "settlement_asset",
        "settled_amount",
        "display_state",
        "item_label",
        "kaspa_tx_hash",
    }
    assert set(rec.keys()) == expected_keys
    assert rec["session_id"] == charge["session_id"]
    assert rec["amount_usd"] == "5.00"
    assert rec["fiat_currency"] == "USD"
    assert rec["settlement_asset"] == "KAS"
    assert rec["settled_amount"] is not None
    assert rec["display_state"] == "confirmed"
    assert rec["item_label"] == "Iced Latte"
    assert rec["kaspa_tx_hash"] == txid
    assert rec["confirmed_at"] is not None

    # Owner API key cannot access scoped POS endpoints (401)
    assert (await pay.client.get("/v1/pos/receipts/today", headers=auth1)).status_code == 401


# ---------------------------------------------------------------- MANDATORY 403 Privilege-Escalation Gate


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1/merchants/me", None),
        ("PATCH", "/v1/merchants/me", {"display_name": "Hacked"}),
        ("POST", "/v1/merchants/me/rotate-key", None),
        ("GET", "/v1/endpoints", None),
        ("POST", "/v1/endpoints", {"slug": "evil", "name": "Evil", "upstream_url": "https://example.com"}),
        ("GET", "/v1/webhooks", None),
        ("POST", "/v1/webhooks", {"url": "https://evil.example.com", "event_types": ["payment.confirmed"]}),
        ("GET", "/v1/pay/links", None),
        ("POST", "/v1/pay/links", {"title": "Hijack", "fiat_amount": "1.00"}),
        ("PATCH", "/v1/pay/links/00000000-0000-0000-0000-000000000000", {"title": "Hijack"}),
        ("DELETE", "/v1/pay/links/00000000-0000-0000-0000-000000000000", None),
        ("GET", "/v1/pay/orders", None),
        ("GET", "/v1/pay/export.csv", None),
        ("GET", "/v1/pay/export.json", None),
        ("POST", "/v1/pay/orders/pay_0123456789abcdef0123456789abcdef/refunds", {"reason": "theft"}),
        ("GET", "/v1/settlements", None),
        ("GET", "/v1/analytics", None),
        ("GET", "/v1/tax-report.csv", None),
        ("GET", "/v1/pos/pins", None),
        ("POST", "/v1/pos/pins", {"label": "Backdoor", "pin": "7492"}),
        ("DELETE", "/v1/pos/pins/00000000-0000-0000-0000-000000000000", None),
        ("POST", "/v1/pos/unlock", {"merchant_id": "00000000-0000-0000-0000-000000000000", "pin": "7391"}),
        ("DELETE", "/v1/pos/charges/pay_0123456789abcdef0123456789abcdef", None),
        ("GET", "/v1/pos/charges/pay_0123456789abcdef0123456789abcdef/extra", None),
    ],
)
async def test_pos_token_privilege_escalation_gate_returns_403(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    method: str,
    path: str,
    body: dict[str, Any] | None,
) -> None:
    mid, owner_auth = await _merchant(sessionmaker, f"pos-gate-{uuid.uuid4().hex[:8]}")
    await _create_pin(pay, owner_auth, label="Cashier", pin="3951")
    pos_token = (await _unlock(pay, mid, "3951"))["pos_token"]

    # 1. Via Authorization: Bearer kgpos_...
    r_bearer = await pay.client.request(method, path, json=body, headers=bearer(pos_token))
    assert r_bearer.status_code == 403, (method, path, r_bearer.status_code, r_bearer.text)
    assert r_bearer.json()["error"] == "pos_token_forbidden"

    # 2. Via X-KasGate-POS-Token: kgpos_...
    r_header = await pay.client.request(method, path, json=body, headers={"X-KasGate-POS-Token": pos_token})
    assert r_header.status_code == 403, (method, path, r_header.status_code, r_header.text)
    assert r_header.json()["error"] == "pos_token_forbidden"

    # 3. Even when combined with a valid owner API key, X-KasGate-POS-Token MUST still trigger 403!
    combined = {**owner_auth, "X-KasGate-POS-Token": pos_token}
    r_combo = await pay.client.request(method, path, json=body, headers=combined)
    assert r_combo.status_code == 403, (method, path, r_combo.status_code, r_combo.text)
    assert r_combo.json()["error"] == "pos_token_forbidden"


async def test_inactive_merchant_cannot_use_existing_pos_token(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-disabled")
    await _create_pin(pay, auth, label="Counter", pin="6392")
    tok = (await _unlock(pay, mid, "6392"))["pos_token"]

    async with sessionmaker() as db:
        await db.execute(update(Merchant).where(Merchant.id == uuid.UUID(mid)).values(is_active=False))
        await db.commit()

    res = await pay.client.get("/v1/pos/receipts/today", headers=bearer(tok))
    assert res.status_code == 401
    unlock = await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "6392"})
    assert unlock.status_code == 401


# ---------------------------------------------------------------- Round 1 review fixes


async def test_unlock_rate_limit_is_atomic_under_concurrency(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-rl-race")
    await _create_pin(pay, auth, label="Counter", pin="9274")
    responses = await asyncio.gather(
        *(pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "1948"}) for _ in range(20))
    )
    codes = [r.status_code for r in responses]
    assert codes.count(401) <= POS_UNLOCK_MAX_FAILS, codes
    assert codes.count(401) + codes.count(429) == 20, codes
    assert codes.count(429) >= 15, codes
    for r in responses:
        if r.status_code == 429:
            assert r.json()["error"] == "rate_limited"
            assert int(r.headers["retry-after"]) >= 1


async def test_unlock_success_clears_the_attempt_counter(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-rl-reset")
    await _create_pin(pay, auth, label="Counter", pin="9274")
    for _ in range(POS_UNLOCK_MAX_FAILS):
        assert (await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "1948"})).status_code == 401
    assert (await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "9274"})).status_code == 429
    await pay.redis.delete(pos_routes._unlock_fail_key("127.0.0.1", mid))
    for key in [k async for k in pay.redis.scan_iter(match="kasgate:pos:unlock:fail:*")]:
        await pay.redis.delete(key)
    for _ in range(POS_UNLOCK_MAX_FAILS - 1):
        assert (await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "1948"})).status_code == 401
    assert (await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "9274"})).status_code == 200
    for _ in range(POS_UNLOCK_MAX_FAILS):
        assert (await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "1948"})).status_code == 401


async def test_unlock_fails_closed_when_redis_is_unavailable(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    mid, auth = await _merchant(sessionmaker, "pos-rl-down")
    await _create_pin(pay, auth, label="Counter", pin="9274")

    async def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise RedisConnectionError("redis down")

    monkeypatch.setattr(pay.redis, "eval", broken)
    monkeypatch.setattr(pos_routes, "reserve_unlock_attempt", broken)
    res = await pay.client.post("/v1/pos/unlock", json={"merchant_id": mid, "pin": "9274"})
    assert res.status_code == 503, res.text
    assert res.json()["error"] == "service_unavailable"


async def test_unlock_runs_exactly_one_scrypt(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-one-scrypt")
    pins = ["7391", "8462", "9274", "6183", "5293", "4826", "3951", "6392", "7482", "3859"]
    for i, pin in enumerate(pins):
        await _create_pin(pay, auth, label=f"Staff {i}", pin=pin)

    real = hashlib.scrypt
    calls = {"n": 0}

    def counting(*args: Any, **kwargs: Any) -> bytes:
        calls["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", counting)

    async def unlock(merchant_id: str, pin: str) -> int:
        calls["n"] = 0
        response = await pay.client.post("/v1/pos/unlock", json={"merchant_id": merchant_id, "pin": pin})
        assert calls["n"] == 1, (merchant_id, pin, calls["n"])
        return int(response.status_code)

    assert await unlock(mid, "3859") == 200
    assert await unlock(mid, "1948") == 401
    assert await unlock(str(uuid.uuid4()), "3859") == 401
    assert await unlock("not-a-uuid", "3859") == 401


async def test_concurrent_duplicate_pin_creation_is_409_and_deactivation_frees_the_pin(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    mid, auth = await _merchant(sessionmaker, "pos-dup-race")
    results = await asyncio.gather(
        *(
            pay.client.post("/v1/pos/pins", json={"label": f"Counter {i}", "pin": "7391"}, headers=auth)
            for i in range(6)
        )
    )
    codes = sorted(r.status_code for r in results)
    assert codes.count(201) == 1, [(r.status_code, r.text) for r in results]
    assert codes.count(409) == 5, codes
    for r in results:
        if r.status_code == 409:
            assert r.json()["error"] == "pos_pin_already_exists"
    created = next(r.json() for r in results if r.status_code == 201)
    async with sessionmaker() as db:
        active = (
            await db.execute(
                select(func.count())
                .select_from(PosStaffPin)
                .where(PosStaffPin.merchant_id == uuid.UUID(mid), PosStaffPin.is_active.is_(True))
            )
        ).scalar_one()
    assert active == 1

    deleted = await pay.client.delete(f"/v1/pos/pins/{created['id']}", headers=auth)
    assert deleted.status_code == 200
    again = await pay.client.post("/v1/pos/pins", json={"label": "Counter again", "pin": "7391"}, headers=auth)
    assert again.status_code == 201, again.text
    assert (await _unlock(pay, mid, "7391"))["pos_token"].startswith("kgpos_")


@pytest.mark.parametrize("value", [True, False])
async def test_pos_charge_rejects_boolean_fiat_amount(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], value: bool
) -> None:
    mid, auth = await _merchant(sessionmaker, f"pos-bool-{int(value)}")
    await _create_pin(pay, auth, label="Counter", pin="5293")
    tok = (await _unlock(pay, mid, "5293"))["pos_token"]
    res = await pay.client.post("/v1/pos/charges", json={"fiat_amount": value}, headers=bearer(tok))
    assert res.status_code == 422, res.text


def test_verify_pos_pin_rejects_out_of_bounds_scrypt_parameters() -> None:
    stored = hash_pos_pin("7391")
    assert verify_pos_pin("7391", stored) is True
    parts = stored.split("$")
    for idx, bad in ((1, "32768"), (1, "1024"), (2, "16"), (3, "2")):
        altered = list(parts)
        altered[idx] = bad
        assert verify_pos_pin("7391", "$".join(altered)) is False, (idx, bad)
    short_salt = list(parts)
    short_salt[4] = parts[4][:16]
    assert verify_pos_pin("7391", "$".join(short_salt)) is False
