"""KasGate Pay v2 (Invisible Crypto) Phase A: payment links, quote refresh, display_state, v2 webhooks, exports."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import asyncio
import csv
import io
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import pay_checkout
from app.config import SOMPI_PER_KAS
from app.models import PayLink, PayOrder, WebhookDelivery, WebhookEvent
from app.pay_checkout import session_key
from app.pay_links import RESERVED_SLUGS
from app.pay_ops import BOOKKEEPING_COLUMNS, CSV_COLUMNS
from app.pay_orders import complete_single_use_link
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, SettingsOverride, bearer, seed_endpoint
from tests.test_pay_checkout import STUB_DAA, PayHarness, _tx, pay  # noqa: F401

V2_EVENTS = ["payment.detected", "payment.confirmed", "settlement.completed", "payment.expired"]


async def _merchant(
    pay: PayHarness, maker: async_sessionmaker[AsyncSession], slug: str, address: str = MERCHANT_ADDRESS
) -> tuple[str, dict[str, str]]:
    seed = await seed_endpoint(maker, slug=slug, address=address)
    return str(seed.merchant_id), bearer(seed.api_key)


async def _link(pay: PayHarness, auth: dict[str, str], **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"title": "Coffee", "amount_mode": "fixed", "fiat_amount": "4.50"}
    body.update(fields)
    response = await pay.client.post(
        "/v1/pay/links", json={k: v for k, v in body.items() if v is not None}, headers=auth
    )
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


async def _events(maker: async_sessionmaker[AsyncSession], merchant_id: str) -> list[str]:
    async with maker() as db:
        rows = await db.execute(
            select(WebhookEvent.event_type)
            .where(WebhookEvent.merchant_id == uuid.UUID(merchant_id))
            .order_by(WebhookEvent.created_at, WebhookEvent.event_type)
        )
        return [str(row) for row in rows.scalars()]


async def _hook(pay: PayHarness, auth: dict[str, str], types: list[str]) -> dict[str, Any]:
    response = await pay.client.post(
        "/v1/webhooks", json={"url": "https://hooks.example.com/v2", "event_types": types}, headers=auth
    )
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


# ---------------------------------------------------------------- payment links: CRUD


async def test_link_crud_and_merchant_isolation(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-crud")
    _, other = await _merchant(pay, sessionmaker, "v2-crud-other", OTHER_ADDRESS)
    link = await _link(pay, auth, slug="coffee-shop", description="Two coffees")
    assert link["slug"] == "coffee-shop" and link["status"] == "active" and link["reusable"] is True
    assert link["fiat_amount"] == "4.50" and link["fiat_currency"] == "USD" and link["settlement_asset"] == "KAS"
    assert link["url"].endswith("/pay/coffee-shop")
    listed = (await pay.client.get("/v1/pay/links", headers=auth)).json()
    assert listed["total"] == 1 and listed["links"][0]["id"] == link["id"]
    assert (await pay.client.get("/v1/pay/links", headers=other)).json()["total"] == 0
    got = await pay.client.get(f"/v1/pay/links/{link['id']}", headers=auth)
    assert got.status_code == 200 and got.json()["description"] == "Two coffees"
    for method in ("get", "patch", "delete"):
        kwargs: dict[str, Any] = {"headers": other}
        if method == "patch":
            kwargs["json"] = {"title": "Hijack"}
        response = await getattr(pay.client, method)(f"/v1/pay/links/{link['id']}", **kwargs)
        assert response.status_code == 404, (method, response.text)
    patched = await pay.client.patch(
        f"/v1/pay/links/{link['id']}", json={"title": "Tea", "settlement_asset": "usdc"}, headers=auth
    )
    assert patched.status_code == 200 and patched.json()["title"] == "Tea"
    assert patched.json()["settlement_asset"] == "USDC"
    deleted = await pay.client.delete(f"/v1/pay/links/{link['id']}", headers=auth)
    assert deleted.status_code == 200 and deleted.json()["status"] == "inactive"
    assert (await pay.client.get("/v1/pay/links")).status_code == 401
    assert (await pay.client.get("/v1/pay/links/not-a-uuid", headers=auth)).status_code == 404


async def test_link_validation_reserved_slugs_and_amounts(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-validate")
    for reserved in sorted(RESERVED_SLUGS):
        response = await pay.client.post(
            "/v1/pay/links", json={"title": "x", "fiat_amount": "1.00", "slug": reserved}, headers=auth
        )
        assert (response.status_code, response.json()["error"]) == (422, "reserved_slug"), reserved
    for bad in ("bad_slug", "-lead", "trail-", "a b"):
        response = await pay.client.post(
            "/v1/pay/links", json={"title": "x", "fiat_amount": "1.00", "slug": bad}, headers=auth
        )
        assert response.status_code == 422, bad
    auto = await _link(pay, auth)
    assert len(auto["slug"]) == 10 and auto["slug"].isalnum() and auto["slug"] == auto["slug"].lower()
    dup = await pay.client.post(
        "/v1/pay/links", json={"title": "x", "fiat_amount": "1.00", "slug": auto["slug"]}, headers=auth
    )
    assert (dup.status_code, dup.json()["error"]) == (409, "slug_taken")
    cases = [
        {"title": "x", "amount_mode": "fixed"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "0"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "1.00", "min_fiat_amount": "1.00"},
        {"title": "x", "amount_mode": "custom", "fiat_amount": "1.00"},
        {"title": "x", "amount_mode": "custom", "min_fiat_amount": "5.00", "max_fiat_amount": "2.00"},
        {"title": "x", "amount_mode": "custom", "min_fiat_amount": "0"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "1.234"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": 1.5},
        {"title": "   ", "amount_mode": "fixed", "fiat_amount": "1.00"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "1.00", "fiat_currency": "EUR"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "1.00", "settlement_asset": "BTC"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "1.00", "expires_at": "2000-01-01T00:00:00Z"},
        {"title": "x", "amount_mode": "fixed", "fiat_amount": "1.00", "merchant_id": "other"},
    ]
    for body in cases:
        response = await pay.client.post("/v1/pay/links", json=body, headers=auth)
        assert response.status_code == 422, (body, response.text)
    custom = await _link(pay, auth, amount_mode="custom", fiat_amount=None, min_fiat_amount="2", max_fiat_amount="20")
    assert custom["fiat_amount"] is None and custom["min_fiat_amount"] == "2.00"


async def test_public_link_leaks_no_merchant_secrets(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-public")
    link = await _link(pay, auth)
    response = await pay.client.get(f"/v1/pay/links/public/{link['slug']}")
    assert response.status_code == 200
    assert set(response.json()) == {
        "id",
        "slug",
        "merchant_display_name",
        "title",
        "description",
        "amount_mode",
        "fiat_amount",
        "min_fiat_amount",
        "max_fiat_amount",
        "fiat_currency",
        "settlement_asset",
        "reusable",
        "status",
        "expires_at",
    }
    assert response.json()["merchant_display_name"] == "Acme"
    assert merchant_id not in response.text and "api_key" not in response.text and "secret" not in response.text
    # "public" is never swallowed by the merchant /{link_id} route.
    assert (await pay.client.get("/v1/pay/links/public/does-not-exist")).status_code == 404


async def test_public_link_sessions_fixed_and_custom_bounds(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-bounds")
    fixed = await _link(pay, auth)
    url = f"/v1/pay/links/public/{fixed['slug']}/sessions"
    opened = await pay.client.post(url, json={})
    assert opened.status_code == 201, opened.text
    session = opened.json()
    assert session["amount_usd"] == "4.50" and session["merchant_id"] == merchant_id
    assert session["settlement_address"] == MERCHANT_ADDRESS and session["display_state"] == "ready_to_pay"
    assert (await pay.client.post(url, json={"fiat_amount": "4.50"})).status_code == 201
    mismatch = await pay.client.post(url, json={"fiat_amount": "5.00"})
    assert (mismatch.status_code, mismatch.json()["error"]) == (409, "amount_mismatch")
    custom = await _link(
        pay, auth, amount_mode="custom", fiat_amount=None, min_fiat_amount="2.00", max_fiat_amount="20"
    )
    curl = f"/v1/pay/links/public/{custom['slug']}/sessions"
    assert (await pay.client.post(curl, json={})).status_code == 422
    for amount in ("1.99", "20.01", "0"):
        assert (await pay.client.post(curl, json={"fiat_amount": amount})).status_code == 422, amount
    for amount in ("2.00", "7.25", "20.00"):
        ok = await pay.client.post(curl, json={"fiat_amount": amount})
        assert ok.status_code == 201 and ok.json()["amount_usd"] == amount, ok.text
    stored = await pay.redis.get(session_key(session["session_id"]))
    assert stored is not None and fixed["id"] in stored


async def test_inactive_and_expired_links_refuse_new_sessions(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-inactive")
    link = await _link(pay, auth)
    await pay.client.delete(f"/v1/pay/links/{link['id']}", headers=auth)
    refused = await pay.client.post(f"/v1/pay/links/public/{link['slug']}/sessions", json={})
    assert (refused.status_code, refused.json()["error"]) == (410, "pay_link_inactive")
    assert (await pay.client.get(f"/v1/pay/links/public/{link['slug']}")).json()["status"] == "inactive"
    soon = await _link(pay, auth, expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat())
    async with sessionmaker.begin() as db:
        await db.execute(
            update(PayLink)
            .where(PayLink.id == uuid.UUID(soon["id"]))
            .values(expires_at=datetime.now(UTC) - timedelta(1))
        )
    expired = await pay.client.post(f"/v1/pay/links/public/{soon['slug']}/sessions", json={})
    assert (expired.status_code, expired.json()["error"]) == (410, "pay_link_expired")
    assert (await pay.client.get(f"/v1/pay/links/public/{soon['slug']}")).json()["status"] == "expired"


async def test_stablecoin_link_without_a_known_payout_address_is_refused(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-stable-link")
    link = await _link(pay, auth, settlement_asset="USDC")
    response = await pay.client.post(f"/v1/pay/links/public/{link['slug']}/sessions", json={})
    assert (response.status_code, response.json()["error"]) == (409, "stablecoin_payout_address_unavailable")


async def test_single_use_link_completes_once_on_confirmation(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-single")
    link = await _link(pay, auth, reusable=False)
    url = f"/v1/pay/links/public/{link['slug']}/sessions"
    first = (await pay.client.post(url, json={})).json()
    second_open = await pay.client.post(url, json={})
    assert (second_open.status_code, second_open.json()["error"]) == (409, "pay_link_session_open")
    confirmed = await pay.confirm(first["session_id"], {"txid": pay.pay(first, "v2-single-1")})
    assert confirmed.status_code == 200 and confirmed.json()["display_state"] == "confirmed", confirmed.text
    public = (await pay.client.get(f"/v1/pay/links/public/{link['slug']}")).json()
    assert public["status"] == "completed"
    again = await pay.client.post(url, json={})
    assert (again.status_code, again.json()["error"]) == (409, "pay_link_completed")
    async with sessionmaker() as db:
        completed_at = (
            await db.execute(select(PayLink.completed_at).where(PayLink.id == uuid.UUID(link["id"])))
        ).scalar_one()
        order_link = (
            await db.execute(select(PayOrder.pay_link_id).where(PayOrder.session_id == first["session_id"]))
        ).scalar_one()
    assert completed_at is not None and str(order_link) == link["id"]
    # A stray second session bound to the same single-use link (e.g. opened before this guard existed) cannot settle.
    stray = await pay.create()
    raw = await pay.redis.get(session_key(stray["session_id"]))
    stored = json.loads(raw)
    stored["pay_link_id"] = link["id"]
    await pay.redis.set(session_key(stray["session_id"]), json.dumps(stored))
    late = await pay.confirm(stray["session_id"], {"txid": pay.pay(stray, "v2-single-2")})
    assert (late.status_code, late.json()["error"]) == (409, "pay_link_completed"), late.text
    assert (await pay.client.get(f"/v1/pay/sessions/{stray['session_id']}")).json()["status"] == "pending"
    assert (await pay.client.get(f"/v1/pay/links/{link['id']}", headers=auth)).json()["status"] == "completed"


async def test_single_use_completion_is_atomic_under_concurrency(
    sessionmaker: async_sessionmaker[AsyncSession], pay: PayHarness
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-race")
    link = await _link(pay, auth, reusable=False)
    link_id = uuid.UUID(link["id"])

    async def attempt() -> bool:
        async with sessionmaker.begin() as db:
            return await complete_single_use_link(db, link_id)

    results = await asyncio.gather(*(attempt() for _ in range(8)))
    assert sum(results) == 1
    reusable = await _link(pay, auth, reusable=True)
    async with sessionmaker.begin() as db:
        assert await complete_single_use_link(db, uuid.UUID(reusable["id"])) is False


async def test_public_link_routes_are_ip_rate_limited(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], override_settings: SettingsOverride
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-rl")
    link = await _link(pay, auth)
    override_settings(rl_unpaid_proxy_per_minute=2)
    codes = [(await pay.client.get(f"/v1/pay/links/public/{link['slug']}")).status_code for _ in range(4)]
    assert codes[:2] == [200, 200] and 429 in codes[2:]


# ---------------------------------------------------------------- quote refresh & display_state


async def test_refresh_requotes_unpaid_session_with_integer_sompi(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-refresh")
    session = await pay.create(headers=auth, merchant_id=merchant_id)
    pay.oracle.rate = Decimal("0.10000000")
    response = await pay.client.post(f"/v1/pay/sessions/{session['session_id']}/refresh")
    assert response.status_code == 200, response.text
    refreshed = response.json()
    base = int((Decimal("12.50") * SOMPI_PER_KAS / Decimal("0.10000000")).to_integral_value(rounding=ROUND_CEILING))
    assert base < refreshed["quoted_sompi"] <= base + 999_999
    assert refreshed["kas_usd_rate"] == "0.10000000" and refreshed["session_id"] == session["session_id"]
    assert refreshed["display_state"] == "ready_to_pay" and refreshed["underpaid_sompi"] == 0
    assert refreshed["net_settlement_sompi"] == refreshed["quoted_sompi"] - refreshed["platform_fee_sompi"]
    assert datetime.fromisoformat(refreshed["expires_at"]) >= datetime.fromisoformat(session["expires_at"])
    async with sessionmaker() as db:
        gross = (
            await db.execute(select(PayOrder.gross_sompi).where(PayOrder.session_id == session["session_id"]))
        ).scalar_one()
    assert gross == refreshed["quoted_sompi"]
    settled = await pay.confirm(session["session_id"], {"txid": pay.pay(refreshed, "v2-refresh-pay")})
    assert settled.status_code == 200, settled.text


async def test_refresh_revives_an_expired_quote(
    pay: PayHarness, monkeypatch: pytest.MonkeyPatch, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    session = await pay.create()
    expires = datetime.fromisoformat(session["expires_at"])
    monkeypatch.setattr(pay_checkout, "_now", lambda: expires + timedelta(seconds=5))
    got = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert got["display_state"] == "quote_expired"
    refreshed = await pay.client.post(f"/v1/pay/sessions/{session['session_id']}/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["display_state"] == "ready_to_pay"
    assert datetime.fromisoformat(refreshed.json()["expires_at"]) == expires + timedelta(seconds=5 + 900)
    confirmed = await pay.confirm(session["session_id"], {"txid": pay.pay(refreshed.json(), "v2-revive")})
    assert confirmed.status_code == 200, confirmed.text


async def test_refresh_is_409_once_settled(pay: PayHarness) -> None:
    session = await pay.create()
    assert (
        await pay.confirm(session["session_id"], {"txid": pay.pay(session, "v2-refresh-settled")})
    ).status_code == 200
    response = await pay.client.post(f"/v1/pay/sessions/{session['session_id']}/refresh")
    assert (response.status_code, response.json()["error"]) == (409, "session_not_refreshable")
    assert (await pay.client.post("/v1/pay/sessions/pay_" + "0" * 32 + "/refresh")).status_code == 404


async def test_refresh_is_ip_rate_limited(pay: PayHarness, override_settings: SettingsOverride) -> None:
    session = await pay.create()
    override_settings(rl_unpaid_proxy_per_minute=2)
    codes = [(await pay.client.post(f"/v1/pay/sessions/{session['session_id']}/refresh")).status_code for _ in range(4)]
    assert 429 in codes


async def test_display_state_underpaid_then_confirmed(pay: PayHarness) -> None:
    session = await pay.create()
    sid = session["session_id"]
    assert session["display_state"] == "ready_to_pay" and session["underpaid_sompi"] == 0
    short = session["quoted_sompi"] - 12_345
    response = await pay.confirm(sid, {"txid": pay.pay(session, "v2-underpaid", amount=short)})
    assert (response.status_code, response.json()["error"]) == (402, "l1_underpaid")
    got = (await pay.client.get(f"/v1/pay/sessions/{sid}")).json()
    assert got["display_state"] == "underpaid" and got["underpaid_sompi"] == 12_345
    assert got["status"] == "pending"
    refreshed = (await pay.client.post(f"/v1/pay/sessions/{sid}/refresh")).json()
    assert refreshed["display_state"] == "ready_to_pay" and refreshed["underpaid_sompi"] == 0
    confirmed = await pay.confirm(sid, {"txid": pay.pay(refreshed, "v2-underpaid-ok")})
    assert confirmed.status_code == 200
    assert confirmed.json()["display_state"] == "confirmed" and confirmed.json()["underpaid_sompi"] == 0


# ---------------------------------------------------------------- webhooks


async def test_v2_webhook_events_emitted_beside_legacy_pay_events(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-hooks")
    hook = await _hook(pay, auth, [*V2_EVENTS, "pay.kas_confirmed", "pay.reconciled"])
    session = await pay.create(headers=auth, merchant_id=merchant_id)
    assert (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "v2-hooks-pay")})).status_code == 200
    events = await _events(sessionmaker, merchant_id)
    for name in (
        "pay.kas_confirmed",
        "pay.reconciled",
        "payment.detected",
        "payment.confirmed",
        "settlement.completed",
    ):
        assert name in events, (name, events)
    async with sessionmaker() as db:
        rows = (
            await db.execute(
                select(WebhookEvent.event_type, WebhookEvent.payload).where(
                    WebhookEvent.merchant_id == uuid.UUID(merchant_id)
                )
            )
        ).all()
        deliveries = (
            await db.execute(select(WebhookDelivery.id).where(WebhookDelivery.merchant_id == uuid.UUID(merchant_id)))
        ).all()
    payloads = {str(kind): payload for kind, payload in rows}
    assert payloads["payment.confirmed"]["type"] == "payment.confirmed"
    assert payloads["payment.confirmed"]["data"]["session_id"] == session["session_id"]
    assert payloads["payment.confirmed"]["data"]["legacy_event_type"] == "pay.kas_confirmed"
    assert payloads["pay.kas_confirmed"]["type"] == "pay.kas_confirmed"
    # one delivery per event to the single subscribed webhook
    assert len(deliveries) == len(rows)
    listed = await pay.client.get(f"/v1/webhooks/{hook['webhook']['id']}/deliveries", headers=auth)
    assert listed.status_code == 200


async def test_legacy_only_subscriber_receives_only_legacy_events(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-legacy")
    await _hook(pay, auth, ["pay.kas_confirmed", "pay.reconciled", "pay.stablecoin_settled"])
    session = await pay.create(headers=auth, merchant_id=merchant_id)
    assert (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "v2-legacy-pay")})).status_code == 200
    events = await _events(sessionmaker, merchant_id)
    assert "pay.kas_confirmed" in events and not set(V2_EVENTS) & set(events)


async def test_payment_expired_event_once_per_quote_window(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-expired")
    await _hook(pay, auth, ["payment.expired"])
    session = await pay.create(headers=auth, merchant_id=merchant_id)
    sid = session["session_id"]
    await pay.client.get(f"/v1/pay/sessions/{sid}")
    assert "payment.expired" not in await _events(sessionmaker, merchant_id)
    expires = datetime.fromisoformat(session["expires_at"])
    monkeypatch.setattr(pay_checkout, "_now", lambda: expires + timedelta(seconds=1))
    for _ in range(3):
        assert (await pay.client.get(f"/v1/pay/sessions/{sid}")).json()["display_state"] == "quote_expired"
    assert (await _events(sessionmaker, merchant_id)).count("payment.expired") == 1


# ---------------------------------------------------------------- exports


async def _set_created(maker: async_sessionmaker[AsyncSession], session_id: str, when: datetime) -> None:
    async with maker.begin() as db:
        await db.execute(update(PayOrder).where(PayOrder.session_id == session_id).values(created_at=when))


async def test_export_bookkeeping_fields_reconcile_to_the_unit(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-export")
    session = await pay.create(headers=auth, merchant_id=merchant_id, order_id="ORD-V2")
    txid = pay.pay(session, "v2-export-pay")
    settled = (await pay.confirm(session["session_id"], {"txid": txid})).json()
    pending = await pay.create(headers=auth, merchant_id=merchant_id)
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    items = {item["session_id"]: item for item in exported["orders"]}
    item = items[session["session_id"]]
    assert item["order_id"] == "ORD-V2" and item["fiat_amount"] == "12.50" and item["fiat_currency"] == "USD"
    assert item["settlement_asset"] == "KAS"
    assert item["settled_amount"] == settled["net_settlement_kas"]
    assert Decimal(item["settled_amount"]) == Decimal(settled["net_settlement_sompi"]) / SOMPI_PER_KAS
    assert item["exchange_rate_snapshot"] == settled["kas_usd_rate"]
    assert item["kaspa_tx_hash"] == txid and item["payout_settlement_tx_hash"] is None
    assert item["confirmed_at"] is not None and item["created_at"].endswith("Z")
    waiting = items[pending["session_id"]]
    assert waiting["settled_amount"] is None and waiting["confirmed_at"] is None and waiting["kaspa_tx_hash"] is None
    text = (await pay.client.get("/v1/pay/export.csv", headers=auth)).text
    rows = {(row["session_id"], row["row_type"]): row for row in csv.DictReader(io.StringIO(text))}
    header = next(csv.reader(io.StringIO(text)))
    assert tuple(header[28 : 28 + len(BOOKKEEPING_COLUMNS)]) == BOOKKEEPING_COLUMNS and header == list(CSV_COLUMNS)
    row = rows[(session["session_id"], "order")]
    assert row["settled_amount"] == item["settled_amount"] and row["kaspa_tx_hash"] == txid
    assert row["fiat_amount"] == "12.50" and row["bookkeeping_settlement_tx_hash"] == ""
    assert row["exchange_rate_snapshot"] == item["exchange_rate_snapshot"]
    assert rows[(pending["session_id"], "order")]["settled_amount"] == ""


async def test_export_date_range_and_asset_filters(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-filters")
    ids = []
    for label in ("a", "b", "c"):
        session = await pay.create(headers=auth, merchant_id=merchant_id)
        assert (await pay.confirm(session["session_id"], {"txid": pay.pay(session, f"v2-filter-{label}")})).status_code
        ids.append(session["session_id"])
    day = datetime(2026, 12, 10, tzinfo=UTC)
    await _set_created(sessionmaker, ids[0], day + timedelta(hours=1))
    await _set_created(sessionmaker, ids[1], day + timedelta(hours=23, minutes=59, seconds=59))
    await _set_created(sessionmaker, ids[2], day + timedelta(days=1))
    async with sessionmaker.begin() as db:
        await db.execute(update(PayOrder).where(PayOrder.session_id == ids[2]).values(settlement_asset="USDC"))

    async def exported(query: str) -> tuple[list[str], list[str]]:
        js = (await pay.client.get(f"/v1/pay/export.json?{query}", headers=auth)).json()
        text = (await pay.client.get(f"/v1/pay/export.csv?{query}", headers=auth)).text
        return (
            sorted(item["session_id"] for item in js["orders"]),
            sorted(row["session_id"] for row in csv.DictReader(io.StringIO(text))),
        )

    same_day = await exported("from=2026-12-10&to=2026-12-10")
    assert same_day[0] == same_day[1] == sorted(ids[:2])
    next_day = await exported("from=2026-12-11&to=2026-12-11")
    assert next_day[0] == next_day[1] == [ids[2]]
    timestamp = await exported("from=2026-12-10T02:00:00Z&to=2026-12-10T23:59:59Z")
    assert timestamp[0] == timestamp[1] == [ids[1]]
    everything = await exported("asset=all")
    assert everything[0] == everything[1] == sorted(ids)
    kas = await exported("asset=kas")
    assert kas[0] == kas[1] == sorted(ids[:2])
    usdc = await exported("asset=USDC")
    assert usdc[0] == usdc[1] == [ids[2]]
    usdt = await exported("asset=usdt")
    assert usdt[0] == usdt[1] == []
    # legacy from_ts / to_ts keep working unchanged
    legacy = await exported("from_ts=2026-12-11")
    assert legacy[0] == [ids[2]]
    for bad in ("asset=BTC", "from=yesterday", "to=2026-13-01"):
        assert (await pay.client.get(f"/v1/pay/export.json?{bad}", headers=auth)).status_code == 422, bad
        assert (await pay.client.get(f"/v1/pay/export.csv?{bad}", headers=auth)).status_code == 422, bad


def test_unused_import_guard() -> None:
    assert STUB_DAA > 0 and _tx("x")


# ---------------------------------------------------------------- review fixes


async def test_concurrent_session_creation_on_single_use_link_opens_one(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-open-race")
    link = await _link(pay, auth, reusable=False)
    url = f"/v1/pay/links/public/{link['slug']}/sessions"
    responses = await asyncio.gather(*(pay.client.post(url, json={}) for _ in range(6)))
    codes = sorted(r.status_code for r in responses)
    assert codes.count(201) == 1, codes
    assert all(r.json()["error"] == "pay_link_session_open" for r in responses if r.status_code != 201)
    # reusable links are not limited
    multi = await _link(pay, auth, reusable=True)
    murl = f"/v1/pay/links/public/{multi['slug']}/sessions"
    again = await asyncio.gather(*(pay.client.post(murl, json={}) for _ in range(3)))
    assert [r.status_code for r in again] == [201, 201, 201]


async def test_single_use_claim_is_released_when_session_creation_fails(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-claim-release")
    link = await _link(pay, auth, reusable=False, amount_mode="custom", fiat_amount=None, min_fiat_amount="1.00")
    url = f"/v1/pay/links/public/{link['slug']}/sessions"
    # invalid amount is rejected before any claim; a valid open then succeeds
    assert (await pay.client.post(url, json={"fiat_amount": "0.10"})).status_code == 422
    pay.oracle.rate = None
    failed = await pay.client.post(url, json={"fiat_amount": "2.00"})
    assert failed.status_code == 503
    pay.oracle.rate = Decimal("0.12500000")
    assert (await pay.client.post(url, json={"fiat_amount": "2.00"})).status_code == 201


async def test_buyer_cannot_override_link_settlement_asset(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-asset-override")
    kas = await _link(pay, auth, settlement_asset="KAS")
    for asset in ("USDC", "USDT", "usdc"):
        response = await pay.client.post(
            f"/v1/pay/links/public/{kas['slug']}/sessions",
            json={"settlement_asset": asset, "buyer_refund_address": OTHER_ADDRESS},
        )
        assert (response.status_code, response.json()["error"]) == (422, "settlement_asset_mismatch"), response.text
    ok = await pay.client.post(f"/v1/pay/links/public/{kas['slug']}/sessions", json={"settlement_asset": "kas"})
    assert ok.status_code == 201 and ok.json()["settlement_asset"] == "KAS"
    assert ok.json()["merchant_authenticated"] is False
    usdc = await _link(pay, auth, settlement_asset="USDC")
    mismatch = await pay.client.post(f"/v1/pay/links/public/{usdc['slug']}/sessions", json={"settlement_asset": "KAS"})
    assert (mismatch.status_code, mismatch.json()["error"]) == (422, "settlement_asset_mismatch")


async def test_usdt_link_keeps_the_merchants_actual_rail(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    from app.pay_links import RAIL_CHAINS

    assert "tron:usdt" not in RAIL_CHAINS and RAIL_CHAINS["bnb:usdt"] == "bnb"
    assert RAIL_CHAINS["solana:usdt"] == "solana" and RAIL_CHAINS["base:usdt"] == "base"


async def test_patch_rejects_past_expires_at(pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-patch-expiry")
    link = await _link(pay, auth)
    past = await pay.client.patch(
        f"/v1/pay/links/{link['id']}", json={"expires_at": "2000-01-01T00:00:00Z"}, headers=auth
    )
    assert (past.status_code, past.json()["error"]) == (422, "invalid_expires_at")
    future = (datetime.now(UTC) + timedelta(days=2)).isoformat()
    ok = await pay.client.patch(f"/v1/pay/links/{link['id']}", json={"expires_at": future}, headers=auth)
    assert ok.status_code == 200 and ok.json()["expires_at"] is not None
    cleared = await pay.client.patch(f"/v1/pay/links/{link['id']}", json={"expires_at": None}, headers=auth)
    assert cleared.status_code == 200 and cleared.json()["expires_at"] is None


def test_display_state_failed_refunded_and_expired_underpaid() -> None:
    base = {
        "session_id": "pay_" + "a" * 32,
        "network": "kaspa:testnet-10",
        "merchant_id": "m",
        "merchant_authenticated": False,
        "item_name": None,
        "sku": None,
        "origin_url": None,
        "amount_usd": "1.00",
        "quoted_sompi": 100,
        "kas_usd_rate": "0.1",
        "kas_usd_rate_source": "oracle",
        "settlement_asset": "KAS",
        "settlement_chain": "kaspa",
        "settlement_address": "a",
        "rail": "kas:kaspa",
        "deposit_address": "a",
        "demo": False,
        "created_at": "2026-12-22T00:00:00.000Z",
        "created_at_daa": 1,
        "expires_at": "2026-12-22T00:15:00.000Z",
    }
    now = datetime(2026, 12, 22, 0, 5, tzinfo=UTC)
    later = datetime(2026, 12, 22, 0, 20, tzinfo=UTC)
    for status in ("failed", "refunded"):
        session = pay_checkout.PaySession.model_validate({**base, "status": status})
        assert pay_checkout.display_state(session, now) == (status, 0)
        assert pay_checkout.display_state(session, later) == (status, 0)
    underpaid = pay_checkout.PaySession.model_validate({**base, "status": "pending", "underpaid_amount_sompi": 7})
    assert pay_checkout.display_state(underpaid, now) == ("underpaid", 7)
    assert pay_checkout.display_state(underpaid, later) == ("quote_expired", 0)


async def test_refresh_limits_and_link_state(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-refresh-limits")
    session = await pay.create()
    sid = session["session_id"]
    for _ in range(pay_checkout.MAX_QUOTE_REFRESHES):
        assert (await pay.client.post(f"/v1/pay/sessions/{sid}/refresh")).status_code == 200
    capped = await pay.client.post(f"/v1/pay/sessions/{sid}/refresh")
    assert (capped.status_code, capped.json()["error"]) == (409, "refresh_limit_reached")

    link = await _link(pay, auth)
    opened = (await pay.client.post(f"/v1/pay/links/public/{link['slug']}/sessions", json={})).json()
    lsid = opened["session_id"]
    assert (await pay.client.post(f"/v1/pay/sessions/{lsid}/refresh")).status_code == 200
    await pay.client.delete(f"/v1/pay/links/{link['id']}", headers=auth)
    refused = await pay.client.post(f"/v1/pay/sessions/{lsid}/refresh")
    assert (refused.status_code, refused.json()["error"]) == (410, "pay_link_inactive")


async def test_export_to_max_date_is_400_not_500(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-max-date")
    for path in ("/v1/pay/export.json", "/v1/pay/export.csv"):
        response = await pay.client.get(f"{path}?to=9999-12-31", headers=auth)
        assert (response.status_code, response.json()["error"]) == (400, "invalid_request")


async def test_public_link_of_disabled_merchant_is_inactive(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    from app.models import Merchant

    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-disabled")
    link = await _link(pay, auth)
    async with sessionmaker.begin() as db:
        await db.execute(update(Merchant).where(Merchant.id == uuid.UUID(merchant_id)).values(is_active=False))
    public = await pay.client.get(f"/v1/pay/links/public/{link['slug']}")
    assert public.status_code == 200 and public.json()["status"] == "inactive"
    opened = await pay.client.post(f"/v1/pay/links/public/{link['slug']}/sessions", json={})
    assert opened.status_code == 410


async def _seed_settlement(
    maker: async_sessionmaker[AsyncSession],
    merchant_id: str,
    rail: str,
    payout_address: str,
    created_at: datetime,
) -> None:
    from app.models import StablecoinSettlement

    order = PayOrder(
        id=uuid.uuid4(),
        session_id="pay_" + uuid.uuid4().hex,
        merchant_id=uuid.UUID(merchant_id),
        settlement_asset="USDT",
        settlement_chain="kaspa",
        rail="kas:kaspa",
        settlement_address=MERCHANT_ADDRESS,
        deposit_address=MERCHANT_ADDRESS,
        amount_usd=Decimal("10.00"),
        gross_sompi=100_000_000,
        kas_usd_rate=Decimal("0.10"),
        platform_fee_sompi=0,
        platform_fee_usd=Decimal("0.00"),
        net_settlement_sompi=100_000_000,
        net_settlement_usd=Decimal("10.00"),
        receipt_id="kgr_" + uuid.uuid4().hex,
        rate_locked_at=created_at,
        rate_expires_at=created_at + timedelta(minutes=15),
    )
    async with maker.begin() as db:
        db.add(order)
        await db.flush()
        db.add(
            StablecoinSettlement(
                id=uuid.uuid4(),
                pay_order_id=order.id,
                merchant_id=uuid.UUID(merchant_id),
                network="kaspa:testnet-10",
                rail=rail,
                provider="mock",
                merchant_payout_usd=Decimal("10"),
                merchant_payout_address=payout_address,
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
                quote_expires_at=created_at + timedelta(minutes=15),
                swap_order_id="seed-" + uuid.uuid4().hex,
                created_at=created_at,
            )
        )


@pytest.mark.parametrize(
    ("live_rail", "live_chain", "live_address"),
    [
        ("bnb:usdt", "bnb", "0x" + "b2" * 20),
        ("solana:usdt", "solana", "So11111111111111111111111111111111111111112"),
    ],
)
async def test_usdt_link_session_skips_a_newer_retired_rail_payout(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    live_rail: str,
    live_chain: str,
    live_address: str,
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, f"v2-live-rail-{live_chain}")
    now = datetime.now(UTC)
    await _seed_settlement(
        maker=sessionmaker,
        merchant_id=merchant_id,
        rail=live_rail,
        payout_address=live_address,
        created_at=now - timedelta(days=2),
    )
    # A newer settlement on the retired TRON rail must not be picked for a new checkout.
    await _seed_settlement(
        maker=sessionmaker,
        merchant_id=merchant_id,
        rail="tron:usdt",
        payout_address="TN3W4H6rK2ce4vX9YnFQHwKENnHjoxb3m9",
        created_at=now - timedelta(days=1),
    )
    link = await _link(pay, auth, settlement_asset="USDT")
    opened = await pay.client.post(
        f"/v1/pay/links/public/{link['slug']}/sessions", json={"buyer_refund_address": OTHER_ADDRESS}
    )
    assert opened.status_code == 201, opened.text
    data = opened.json()
    assert data["settlement_asset"] == "USDT"
    assert data["settlement_chain"] == live_chain
    assert data["settlement_address"].lower() == live_address.lower()


async def test_usdt_link_with_only_retired_rail_payouts_is_refused(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(pay, sessionmaker, "v2-retired-rail-only")
    await _seed_settlement(
        maker=sessionmaker,
        merchant_id=merchant_id,
        rail="tron:usdt",
        payout_address="TN3W4H6rK2ce4vX9YnFQHwKENnHjoxb3m9",
        created_at=datetime.now(UTC) - timedelta(days=1),
    )
    link = await _link(pay, auth, settlement_asset="USDT")
    opened = await pay.client.post(
        f"/v1/pay/links/public/{link['slug']}/sessions", json={"buyer_refund_address": OTHER_ADDRESS}
    )
    assert (opened.status_code, opened.json()["error"]) == (409, "stablecoin_payout_address_unavailable")


async def test_extreme_expires_at_offset_is_422_not_500(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, auth = await _merchant(pay, sessionmaker, "v2-extreme-expiry")
    created = await pay.client.post(
        "/v1/pay/links",
        json={"title": "Coffee", "fiat_amount": "4.50", "expires_at": "9999-12-31T23:59:59-23:59"},
        headers=auth,
    )
    assert (created.status_code, created.json()["error"]) == (422, "invalid_expires_at"), created.text
    link = await _link(pay, auth)
    patched = await pay.client.patch(
        f"/v1/pay/links/{link['id']}", json={"expires_at": "9999-12-31T23:59:59-23:59"}, headers=auth
    )
    assert (patched.status_code, patched.json()["error"]) == (422, "invalid_expires_at"), patched.text
