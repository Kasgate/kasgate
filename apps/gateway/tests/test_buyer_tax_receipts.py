"""Buyer tax receipt download and unified order view (GET /v1/pay/receipts/{session_id}[/csv])."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import csv
import io
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import buyer_receipts
from app.buyer_receipts import CSV_COLUMNS
from app.config import get_settings
from app.models import Merchant, PayLink, PayOrder, StablecoinSettlement
from app.pay_checkout import session_key
from app.pay_ops import csv_safe, kaspa_explorer_url, payout_explorer_url
from tests.conftest import MERCHANT_ADDRESS, OTHER_ADDRESS, SettingsOverride, bearer, seed_endpoint
from tests.test_pay_checkout import (  # noqa: F401  (pytest fixture)
    EVM_INPUT,
    PayHarness,
    _tx,
    pay,
    session_body,
)

SOLANA_ADDRESS = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
SOLANA_SIGNATURE = "5" * 64 + "1" * 24
BASE_PAYOUT = "0x" + "ab" * 32
BNB_PAYOUT = "0x" + "cd" * 32
LINES = [
    {"name": "Sticker pack", "sku": "STK-1", "quantity": 2, "unit_usd": "5.00"},
    {"name": "Shipping", "quantity": 1, "unit_usd": "2.50"},
]
LEAK_MARKERS = (
    "provider",
    "swap_order_id",
    "customer_refund_address",
    "change" + "now",
    "chang" + "elly",
    "0." + "4%",
    "@",
)


async def _merchant(
    maker: async_sessionmaker[AsyncSession], slug: str, address: str = MERCHANT_ADDRESS
) -> tuple[str, dict[str, str]]:
    seed = await seed_endpoint(maker, slug=slug, address=address)
    async with maker() as db:
        await db.execute(update(Merchant).where(Merchant.id == seed.merchant_id).values(email=f"{slug}@example.com"))
        await db.commit()
    return str(seed.merchant_id), bearer(seed.api_key)


async def _settled_kas(
    pay: PayHarness, merchant_id: str, auth: dict[str, str], label: str, **kw: Any
) -> tuple[dict[str, Any], str]:
    fields: dict[str, Any] = {
        "merchant_id": merchant_id,
        "order_id": "ORD-1001",
        "invoice_id": "INV-77",
        "line_items": LINES,
        "customer_refund_address": OTHER_ADDRESS,
    }
    fields.update(kw)
    created = await pay.client.post("/v1/pay/sessions", json=session_body(**fields), headers=auth)
    assert created.status_code == 201, created.text
    session = created.json()
    txid = pay.pay(session, label)
    confirmed = await pay.confirm(session["session_id"], {"txid": txid})
    assert confirmed.status_code == 200, confirmed.text
    data: dict[str, Any] = confirmed.json()
    assert data["status"] == "settled"
    return data, txid


async def _order(maker: async_sessionmaker[AsyncSession], session_id: str) -> PayOrder:
    async with maker() as db:
        return (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


def _assert_no_leaks(body: str) -> None:
    lowered = body.lower()
    for marker in LEAK_MARKERS:
        assert marker not in lowered, marker


# ---------------------------------------------------------------- explorer helpers


def test_canonical_explorer_helpers() -> None:
    txid = "AB" * 32
    assert kaspa_explorer_url(txid, "kaspa:mainnet") == "https://explorer.kaspa.org/txs/" + "ab" * 32
    assert kaspa_explorer_url(txid, "kaspa:testnet-10") == "https://explorer-tn10.kaspa.org/txs/" + "ab" * 32
    for bad in (None, "", "tn10-sandbox:" + "a" * 64, "a" * 63, "g" * 64, "a" * 65, 12):
        assert kaspa_explorer_url(bad, "kaspa:testnet-10") is None
    assert kaspa_explorer_url("a" * 64, "kaspa:devnet") is None
    assert payout_explorer_url("base", BASE_PAYOUT) == "https://basescan.org/tx/" + BASE_PAYOUT
    assert payout_explorer_url("bnb", BNB_PAYOUT) == "https://bscscan.com/tx/" + BNB_PAYOUT
    assert payout_explorer_url("solana", SOLANA_SIGNATURE) == "https://solscan.io/tx/" + SOLANA_SIGNATURE
    for bad in (None, "", "tn10-sandbox:abc", "ab" * 32, "0x" + "zz" * 32):
        assert payout_explorer_url("base", bad) is None
    assert payout_explorer_url("solana", "0" * 70) is None
    assert payout_explorer_url("kaspa", BASE_PAYOUT) is None


def test_csv_safe_covers_raw_and_trimmed_formula_starts() -> None:
    for value in ("=1+1", "+1", "-1", "@SUM(A1)", "\tx", "\rx", "  =HYPERLINK(1)", " \t=1"):
        assert csv_safe(value).startswith("'"), value
    assert csv_safe("Sticker pack") == "Sticker pack"
    assert csv_safe(None) == ""


# ---------------------------------------------------------------- settled direct KAS


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
async def test_settled_direct_kas_receipt_json_and_csv(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
    network: str,
) -> None:
    override_settings(public_base_url="https://api.kasgate.test")
    if network == "kaspa:mainnet":
        # Settings stay testnet-10 (mainnet settings need mainnet treasury / signing opt-in); only the network the
        # receipt reports is switched, which selects the mainnet explorer.
        mainnet = get_settings().model_copy(update={"kaspa_network": "kaspa:mainnet"})
        monkeypatch.setattr(buyer_receipts, "get_settings", lambda: mainnet)
    merchant_id, auth = await _merchant(sessionmaker, "buyer-kas-" + network[-4:])
    settled, txid = await _settled_kas(pay, merchant_id, auth, "buyer-kas-" + network[-4:])
    sid = settled["session_id"]

    response = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["session_id"] == sid and body["status"] == "settled"
    assert body["network"] == network
    assert body["merchant_name"] == "Acme"
    assert body["order_id"] == "ORD-1001" and body["invoice_id"] == "INV-77"
    assert body["receipt_id"].startswith("rcpt_")
    assert body["amount_usd"] == "12.50"
    assert body["settlement_asset"] == "KAS" and body["settlement_chain"] == "kaspa"
    host = "explorer.kaspa.org" if network == "kaspa:mainnet" else "explorer-tn10.kaspa.org"
    assert body["kaspa_input_tx"] == {"txid": txid, "explorer_url": f"https://{host}/txs/{txid}"}
    assert body["payout_tx"] is None
    assert body["line_items"] == [
        {"name": "Sticker pack", "quantity": 2, "unit_price_usd": "5.00", "total_usd": "10.00", "sku": "STK-1"},
        {"name": "Shipping", "quantity": 1, "unit_price_usd": "2.50", "total_usd": "2.50", "sku": None},
    ]
    signed = body["signed_receipt"]
    assert signed["signed"] is True
    assert signed["signature"] == settled["receipt"]["gateway_signature"]
    assert signed["key_id"] == settled["receipt"]["key_id"]
    assert signed["proof"] == settled["receipt"]
    assert signed["keys_url"] == "https://api.kasgate.test/.well-known/kasgate-keys.json"
    assert signed["receipt_url"] == f"https://api.kasgate.test/v1/receipts/{txid}"
    assert (await pay.client.get(f"/v1/receipts/{txid}")).status_code == 200
    _assert_no_leaks(response.text)

    csv_response = await pay.client.get(f"/v1/pay/receipts/{sid}/csv")
    assert csv_response.status_code == 200, csv_response.text
    assert csv_response.headers["content-type"] == "text/csv; charset=utf-8"
    assert csv_response.headers["content-disposition"] == f'attachment; filename="kasgate-tax-receipt-{sid}.csv"'
    assert csv_response.headers["cache-control"] == "no-store"
    assert csv_response.headers["x-content-type-options"] == "nosniff"
    assert "\r\n" in csv_response.text
    rows = _rows(csv_response.text)
    assert tuple(rows[0]) == CSV_COLUMNS and len(CSV_COLUMNS) == 25
    assert len(rows) == 3
    first = dict(zip(CSV_COLUMNS, rows[1], strict=True))
    assert first["item_name"] == "Sticker pack" and first["quantity"] == "2" and first["line_total_usd"] == "10.00"
    assert first["order_total_usd"] == "12.50"
    assert first["kaspa_input_txid"] == txid and first["kaspa_explorer_url"] == f"https://{host}/txs/{txid}"
    assert first["payout_asset"] == "" and first["payout_tx_hash"] == ""
    assert first["bip340_signature"] == signed["signature"]
    assert first["keys_verification_url"] == signed["keys_url"]
    assert rows[2][7] == "Shipping"
    _assert_no_leaks(csv_response.text)


async def test_merchant_order_payload_shares_the_audit_links(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], override_settings: SettingsOverride
) -> None:
    override_settings(public_base_url="https://api.kasgate.test")
    merchant_id, auth = await _merchant(sessionmaker, "buyer-ops")
    settled, txid = await _settled_kas(pay, merchant_id, auth, "buyer-ops")
    order = (await pay.client.get(f"/v1/pay/orders/{settled['session_id']}", headers=auth)).json()
    assert order["kaspa_explorer_url"] == f"https://explorer-tn10.kaspa.org/txs/{txid}"
    assert order["payout_explorer_url"] is None
    assert order["keys_url"] == "https://api.kasgate.test/.well-known/kasgate-keys.json"
    listing = (await pay.client.get("/v1/pay/orders", headers=auth)).json()
    assert listing["orders"][0]["kaspa_explorer_url"] == order["kaspa_explorer_url"]
    exported = (await pay.client.get("/v1/pay/export.json", headers=auth)).json()
    assert exported["orders"][0]["keys_url"] == order["keys_url"]


# ---------------------------------------------------------------- stablecoin payouts


async def _stablecoin_order(
    pay: PayHarness,
    maker: async_sessionmaker[AsyncSession],
    slug: str,
    asset: str,
    chain: str,
    payout_hash: str,
) -> tuple[str, str, dict[str, str]]:
    """A settled order turned into a finished stablecoin settlement (the buyer receipt only reads these rows)."""
    merchant_id, auth = await _merchant(maker, slug)
    settled, txid = await _settled_kas(pay, merchant_id, auth, slug)
    order = await _order(maker, settled["session_id"])
    rail = f"{chain}:{asset.lower()}"
    now = datetime.now(UTC)
    async with maker() as db:
        await db.execute(
            update(PayOrder)
            .where(PayOrder.id == order.id)
            .values(
                settlement_asset=asset,
                settlement_chain=chain,
                rail=f"{asset.lower()}:{chain}",
                reconciliation_status="stablecoin_settled",
            )
        )
        db.add(
            StablecoinSettlement(
                pay_order_id=order.id,
                merchant_id=order.merchant_id,
                network="kaspa:testnet-10",
                rail=rail,
                provider="mock",
                status="finished",
                merchant_payout_usd=Decimal("12.400000"),
                merchant_payout_address=SOLANA_ADDRESS if chain == "solana" else EVM_INPUT.lower(),
                buyer_refund_address=OTHER_ADDRESS,
                swap_deposit_address="kaspatest:qqdepositdepositdepositdepositdepositdepositdepositdepositaaa",
                treasury_address="kaspatest:qqtreasurytreasurytreasurytreasurytreasurytreasurytreasurytrs",
                swap_input_sompi=order.gross_sompi,
                protocol_fee_sompi=0,
                total_buyer_sompi=order.gross_sompi,
                oracle_kas_usd=Decimal("0.12500000"),
                oracle_sources_used=3,
                oracle_dispersion_bps=10,
                spread_bps=0,
                rate_id="rate-1",
                quote_expires_at=now,
                buyer_kas_txid=txid,
                swap_order_id="swap-" + slug,
                merchant_stablecoin_tx_hash=payout_hash,
                settled_at=now,
            )
        )
        await db.commit()
    return settled["session_id"], txid, auth


@pytest.mark.parametrize(
    ("asset", "chain", "payout_hash", "explorer"),
    [
        ("USDC", "base", BASE_PAYOUT, "https://basescan.org/tx/" + BASE_PAYOUT),
        ("USDT", "base", BASE_PAYOUT, "https://basescan.org/tx/" + BASE_PAYOUT),
        ("USDT", "bnb", BNB_PAYOUT, "https://bscscan.com/tx/" + BNB_PAYOUT),
        ("USDT", "solana", SOLANA_SIGNATURE, "https://solscan.io/tx/" + SOLANA_SIGNATURE),
    ],
)
async def test_settled_stablecoin_receipt_has_payout_explorer_link(
    pay: PayHarness,
    sessionmaker: async_sessionmaker[AsyncSession],
    asset: str,
    chain: str,
    payout_hash: str,
    explorer: str,
) -> None:
    sid, txid, auth = await _stablecoin_order(
        pay, sessionmaker, f"buyer-{asset}-{chain}".lower(), asset, chain, payout_hash
    )
    response = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["settlement_asset"] == asset and body["settlement_chain"] == chain
    assert body["kaspa_input_tx"]["txid"] == txid
    assert body["payout_tx"] == {
        "asset": asset,
        "chain": chain,
        "tx_hash": payout_hash,
        "explorer_url": explorer,
        "status": "finished",
    }
    _assert_no_leaks(response.text)
    rows = _rows((await pay.client.get(f"/v1/pay/receipts/{sid}/csv")).text)
    first = dict(zip(CSV_COLUMNS, rows[1], strict=True))
    assert (first["payout_asset"], first["payout_chain"], first["payout_tx_hash"]) == (asset, chain, payout_hash)
    assert first["payout_explorer_url"] == explorer
    order = (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).json()
    assert order["payout_explorer_url"] == explorer
    assert order["kaspa_explorer_url"] == f"https://explorer-tn10.kaspa.org/txs/{txid}"


async def test_unverified_stablecoin_payout_hash_is_not_exposed(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    sid, _, _ = await _stablecoin_order(pay, sessionmaker, "buyer-unverified", "USDC", "base", BASE_PAYOUT)
    async with sessionmaker() as db:
        await db.execute(update(StablecoinSettlement).values(status="sending", settled_at=None))
        await db.commit()
    body = (await pay.client.get(f"/v1/pay/receipts/{sid}")).json()
    assert body["payout_tx"]["tx_hash"] is None and body["payout_tx"]["explorer_url"] is None
    assert body["payout_tx"]["status"] == "sending"


# ---------------------------------------------------------------- sandbox / malformed hashes


async def test_sandbox_refs_have_null_explorer_links(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(sessionmaker, "buyer-sandbox")
    created = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(
            merchant_id=merchant_id,
            demo=True,
            settlement_asset="USDC",
            settlement_chain="base",
            settlement_address=EVM_INPUT,
        ),
        headers=auth,
    )
    assert created.status_code == 201, created.text
    sid = created.json()["session_id"]
    settled = await pay.confirm(sid, {"sandbox_simulate": True})
    assert settled.status_code == 200 and settled.json()["status"] == "settled"
    response = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["kaspa_input_tx"] == {"txid": None, "explorer_url": None}
    assert body["payout_tx"]["asset"] == "USDC" and body["payout_tx"]["chain"] == "base"
    assert str(body["payout_tx"]["tx_hash"]).startswith("tn10-sandbox:")
    assert body["payout_tx"]["explorer_url"] is None
    # Sandbox receipts are never stored for GET /v1/receipts/{id}.
    assert body["signed_receipt"]["receipt_url"] is None
    order = (await pay.client.get(f"/v1/pay/orders/{sid}", headers=auth)).json()
    assert order["kaspa_explorer_url"] is None and order["payout_explorer_url"] is None

    async with sessionmaker() as db:
        await db.execute(
            update(PayOrder).where(PayOrder.session_id == sid).values(kas_tx_id="tn10-sandbox:" + "a" * 51)
        )
        await db.commit()
    body = (await pay.client.get(f"/v1/pay/receipts/{sid}")).json()
    assert body["kaspa_input_tx"] == {"txid": None, "explorer_url": None}


async def test_unsigned_receipt_when_no_stored_proof(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(sessionmaker, "buyer-unsigned")
    settled, _ = await _settled_kas(pay, merchant_id, auth, "buyer-unsigned")
    sid = settled["session_id"]
    async with sessionmaker() as db:
        await db.execute(update(PayOrder).where(PayOrder.session_id == sid).values(receipt_proof=None))
        await db.commit()
    signed = (await pay.client.get(f"/v1/pay/receipts/{sid}")).json()["signed_receipt"]
    assert signed["signed"] is False and signed["proof"] is None
    assert signed["key_id"] is None and signed["signature"] is None and signed["receipt_url"] is None
    assert signed["keys_url"].endswith("/.well-known/kasgate-keys.json")
    assert signed["receipt_id"] == settled["receipt_id"]


# ---------------------------------------------------------------- 404 gates


async def test_pending_unknown_and_malformed_ids_are_404(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(sessionmaker, "buyer-404")
    created = await pay.client.post(
        "/v1/pay/sessions", json=session_body(merchant_id=merchant_id, order_id="PEND-1"), headers=auth
    )
    pending = created.json()["session_id"]
    bad_ids = [
        pending,
        "pay_" + "0" * 32,
        "pay_" + "A" * 32,
        "pay_123",
        "PAY_" + "0" * 32,
        "pay_" + "0" * 33,
        "..%2Fetc",
        "abc",
    ]
    for bad in bad_ids:
        for suffix in ("", "/csv"):
            response = await pay.client.get(f"/v1/pay/receipts/{bad}{suffix}")
            assert response.status_code == 404, (bad, suffix, response.status_code, response.text)
            if bad != "..%2Fetc":  # a path the router itself does not match gets the framework 404
                assert response.json() == {"error": "receipt_not_found"}
            if bad != "..%2Fetc":
                assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("status", ["failed", "expired", "refunded", "processing"])
async def test_non_settled_redis_sessions_are_404(pay: PayHarness, status: str) -> None:
    session = await pay.create()
    sid = session["session_id"]
    raw = await pay.redis.get(session_key(sid))
    from app.pay_checkout import PaySession

    stored = PaySession.model_validate_json(raw)
    await pay.redis.set(session_key(sid), stored.model_copy(update={"status": status}).model_dump_json())
    for suffix in ("", "/csv"):
        assert (await pay.client.get(f"/v1/pay/receipts/{sid}{suffix}")).status_code == 404


async def test_redis_fallback_for_settled_session_without_order_row(pay: PayHarness) -> None:
    # An unauthenticated demo session is never persisted: the settled Redis session is the fallback.
    session = await pay.create(demo=True, item_name="Demo mug", sku="MUG-1")
    sid = session["session_id"]
    assert (await pay.client.get(f"/v1/pay/receipts/{sid}")).status_code == 404
    settled = await pay.confirm(sid, {"sandbox_simulate": True})
    assert settled.status_code == 200 and settled.json()["status"] == "settled"
    response = await pay.client.get(f"/v1/pay/receipts/{sid}")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "settled" and body["merchant_name"] == "acme-shop"
    assert body["line_items"] == [
        {"name": "Demo mug", "quantity": 1, "unit_price_usd": "12.50", "total_usd": "12.50", "sku": "MUG-1"}
    ]
    assert body["signed_receipt"]["signed"] is True and body["signed_receipt"]["receipt_url"] is None
    assert (await pay.client.get(f"/v1/pay/receipts/{sid}/csv")).status_code == 200
    _assert_no_leaks(response.text)


# ---------------------------------------------------------------- line items


async def test_synthesized_line_item_from_item_name(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(sessionmaker, "buyer-lines")
    settled, _ = await _settled_kas(pay, merchant_id, auth, "buyer-lines", line_items=None, item_name="Blue mug")
    body = (await pay.client.get(f"/v1/pay/receipts/{settled['session_id']}")).json()
    assert body["line_items"] == [
        {"name": "Blue mug", "quantity": 1, "unit_price_usd": "12.50", "total_usd": "12.50", "sku": "STK-1"}
    ]


async def test_synthesized_line_item_from_pay_link_title_or_default(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(sessionmaker, "buyer-link")
    settled, _ = await _settled_kas(pay, merchant_id, auth, "buyer-link", line_items=None, item_name=None, sku=None)
    sid = settled["session_id"]
    order = await _order(sessionmaker, sid)
    await pay.redis.delete(session_key(sid))
    body = (await pay.client.get(f"/v1/pay/receipts/{sid}")).json()
    assert body["line_items"][0]["name"] == "KasGate Pay purchase"
    async with sessionmaker() as db:
        link = PayLink(
            merchant_id=order.merchant_id,
            slug="coffee",
            title="Coffee subscription",
            amount_mode="fixed",
            fiat_amount=Decimal("12.50"),
        )
        db.add(link)
        await db.flush()
        await db.execute(update(PayOrder).where(PayOrder.id == order.id).values(pay_link_id=link.id))
        await db.commit()
    body = (await pay.client.get(f"/v1/pay/receipts/{sid}")).json()
    assert body["line_items"] == [
        {
            "name": "Coffee subscription",
            "quantity": 1,
            "unit_price_usd": "12.50",
            "total_usd": "12.50",
            "sku": None,
        }
    ]


# ---------------------------------------------------------------- CSV formula injection


async def test_csv_formula_injection_is_neutralised(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, auth = await _merchant(sessionmaker, "buyer-csv")
    hostile = [
        {"name": '=HYPERLINK("http://x")', "quantity": 1, "unit_usd": "2.50"},
        {"name": "  +cmd", "quantity": 1, "unit_usd": "2.50"},
        {"name": "-2+3", "quantity": 1, "unit_usd": "2.50"},
        {"name": "@SUM(A1:A2)", "quantity": 1, "unit_usd": "2.50"},
        {"name": "\tTabbed", "quantity": 1, "unit_usd": "2.50"},
    ]
    settled, _ = await _settled_kas(pay, merchant_id, auth, "buyer-csv", line_items=None)
    sid = settled["session_id"]
    async with sessionmaker() as db:
        await db.execute(update(PayOrder).where(PayOrder.session_id == sid).values(line_items=hostile))
        await db.commit()
    async with sessionmaker() as db:
        await db.execute(
            update(Merchant).where(Merchant.id == uuid.UUID(merchant_id)).values(display_name="  =Merchant")
        )
        await db.commit()
    response = await pay.client.get(f"/v1/pay/receipts/{sid}/csv")
    assert response.status_code == 200
    rows = _rows(response.text)
    names = [row[7] for row in rows[1:]]
    assert names == ['\'=HYPERLINK("http://x")', "'  +cmd", "'-2+3", "'@SUM(A1:A2)", "'\tTabbed"]
    assert all(row[4] == "'  =Merchant" for row in rows[1:])


# ---------------------------------------------------------------- rate limit


async def test_ip_rate_limit_returns_429(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], override_settings: SettingsOverride
) -> None:
    override_settings(rate_limit_enabled=True, rl_buyer_tax_receipt_per_minute=60)
    unknown = "pay_" + "1" * 32
    statuses = [(await pay.client.get(f"/v1/pay/receipts/{unknown}")).status_code for _ in range(60)]
    assert set(statuses) == {404}
    limited = await pay.client.get(f"/v1/pay/receipts/{unknown}/csv")
    assert limited.status_code == 429
