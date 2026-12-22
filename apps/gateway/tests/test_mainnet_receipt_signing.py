"""Opt-in BIP-340 receipt signing on kaspa:mainnet (RECEIPT_SIGNING_MAINNET_ENABLED)."""

# ruff: noqa: F811  (the pay fixture is imported from test_pay_checkout)

import sys
from dataclasses import dataclass
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import config
from app.config import Settings, get_settings
from app.pay_checkout import get_l1_verifier
from app.receipts import ReceiptVerificationError, verify_receipt
from tests.conftest import bearer, seed_endpoint
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX
from tests.test_mainnet_config_dry_run import mainnet_env
from tests.test_pay_checkout import STUB_DAA, PayHarness, _tx, pay  # noqa: F401
from tests.test_pay_v2_auto_confirm import FakeUtxoEngine, _unwire_utxo_engine, _wire_utxo_engine

MAINNET = "kaspa:mainnet"


def _load(monkeypatch: pytest.MonkeyPatch, **overrides: str) -> Settings:
    for key, value in mainnet_env(**overrides).items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


# ---------------------------------------------------------------- settings gate


def test_mainnet_receipt_key_rejected_when_opt_in_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError, match="RECEIPT_SIGNING_MAINNET_ENABLED=true"):
        _load(monkeypatch, RECEIPT_SIGNING_KEY=TEST_RECEIPT_SECRET_HEX)
    monkeypatch.setenv("RECEIPT_SIGNING_MAINNET_ENABLED", "false")
    with pytest.raises(ValidationError, match="RECEIPT_SIGNING_MAINNET_ENABLED=true"):
        Settings(_env_file=None)


@pytest.mark.parametrize("key", [None, ""])
def test_opt_in_without_receipt_key_is_rejected(monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    overrides = {"RECEIPT_SIGNING_MAINNET_ENABLED": "true"}
    if key is not None:
        overrides["RECEIPT_SIGNING_KEY"] = key
    with pytest.raises(ValidationError, match="requires RECEIPT_SIGNING_KEY"):
        _load(monkeypatch, **overrides)


def test_opt_in_without_receipt_key_is_rejected_on_testnet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECEIPT_SIGNING_MAINNET_ENABLED", "true")
    monkeypatch.delenv("RECEIPT_SIGNING_KEY", raising=False)
    with pytest.raises(ValidationError, match="requires RECEIPT_SIGNING_KEY"):
        Settings(_env_file=None)


def test_mainnet_receipt_key_accepted_with_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _load(monkeypatch, RECEIPT_SIGNING_KEY=TEST_RECEIPT_SECRET_HEX, RECEIPT_SIGNING_MAINNET_ENABLED="true")
    assert settings.kaspa_network == MAINNET
    assert settings.receipt_signing_mainnet_enabled is True
    assert settings.receipt_signing_key is not None


def test_mainnet_without_receipt_key_still_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _load(monkeypatch)
    assert settings.receipt_signing_key is None
    assert settings.receipt_signing_mainnet_enabled is False


def test_testnet_receipt_key_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KASPA_NETWORK", "kaspa:testnet-10")
    monkeypatch.setenv("RECEIPT_SIGNING_KEY", TEST_RECEIPT_SECRET_HEX)
    monkeypatch.setenv("RECEIPT_SIGNING_MAINNET_ENABLED", "false")
    settings = Settings(_env_file=None)
    assert settings.kaspa_network == "kaspa:testnet-10"
    assert settings.receipt_signing_key is not None
    monkeypatch.delenv("RECEIPT_SIGNING_MAINNET_ENABLED")
    assert Settings(_env_file=None).receipt_signing_key is not None


# ---------------------------------------------------------------- mainnet gateway flow


def _switch_to_mainnet(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Relabel the running test gateway as kaspa:mainnet with the opt-in receipt key (model_copy skips the
    mainnet_strict startup checks, which the test database and Redis URLs would not pass)."""
    patched = get_settings().model_copy(
        update={
            "kaspa_network": MAINNET,
            "receipt_signing_key": SecretStr(TEST_RECEIPT_SECRET_HEX),
            "receipt_signing_mainnet_enabled": True,
            "public_base_url": "https://gw.kasgate.app",
        }
    )
    original = get_settings

    def fake() -> Settings:
        return patched

    for module in list(sys.modules.values()):
        if getattr(module, "__name__", "").startswith("app") and getattr(module, "get_settings", None) is original:
            monkeypatch.setattr(module, "get_settings", fake)
    monkeypatch.setattr(config, "get_settings", fake)
    return patched


@dataclass(frozen=True)
class _Verification:
    verified: bool
    txid: str
    paid_sompi: int
    expected_address: str
    confirmations_or_accepted: bool
    reason: str
    min_block_daa_score: int | None


async def network_aware_verifier(
    txid: str,
    *,
    expected_address: str,
    min_amount_sompi: int,
    kaspa_engine: Any,
    expected_network: str = "kaspa:testnet-10",
) -> _Verification:
    """Stands in for the production app.pay_addresses verifier, which accepts kaspa:testnet-10 and kaspa:mainnet
    (the local testnet-only shim wired by the auto-confirm tests rejects mainnet)."""
    entries = await kaspa_engine.utxos_for_address(expected_address)
    paid = 0
    daa: int | None = None
    for entry in entries:
        if entry["outpoint"]["transactionId"] == txid:
            paid += int(entry["utxoEntry"]["amount"])
            score = int(entry["utxoEntry"]["blockDaaScore"])
            daa = score if daa is None else min(daa, score)
    ok = paid >= min_amount_sompi and paid > 0
    reason = "verified" if ok else ("underpaid" if paid else "tx_not_found")
    return _Verification(ok, txid, paid, expected_address, paid > 0, reason, daa)


def _mainnet_address() -> str:
    from tests.conftest import MERCHANT_KEY

    return str(MERCHANT_KEY.to_address("mainnet").to_string())


async def _assert_mainnet_receipt(pay: PayHarness, txid: str) -> dict[str, Any]:
    resp = await pay.client.get(f"/v1/receipts/{txid}")
    assert resp.status_code == 200, resp.text
    receipt: dict[str, Any] = resp.json()
    assert receipt["scheme"] == "kasgate-receipt-v2"
    assert receipt["network"] == MAINNET
    assert receipt["gateway_origin"] == "https://gw.kasgate.app"
    assert receipt["key_id"] == TEST_RECEIPT_PUBKEY_HEX
    verify_receipt(receipt, pubkeys=[TEST_RECEIPT_PUBKEY_HEX], network=MAINNET, gateway_origin="https://gw.kasgate.app")
    with pytest.raises(ReceiptVerificationError):
        verify_receipt(receipt, pubkeys=[TEST_RECEIPT_PUBKEY_HEX], network="kaspa:testnet-10")
    return receipt


async def test_mainnet_keys_well_known_publishes_active_pubkey(
    pay: PayHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_to_mainnet(monkeypatch)
    resp = await pay.client.get("/.well-known/kasgate-keys.json")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["network"] == MAINNET
    assert body["receipt_signing_pubkey"] == TEST_RECEIPT_PUBKEY_HEX
    assert body["receipt_signing_pubkeys"][0]["pubkey"] == TEST_RECEIPT_PUBKEY_HEX
    catalog = await pay.client.get("/.well-known/x402")
    assert catalog.json()["receipt_signing_pubkey"] == TEST_RECEIPT_PUBKEY_HEX


async def test_mainnet_pay_link_auto_confirm_issues_v2_receipt(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_to_mainnet(monkeypatch)
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    pay.app.dependency_overrides[get_l1_verifier] = lambda: network_aware_verifier
    try:
        seed = await seed_endpoint(sessionmaker, slug="mn-link", address=_mainnet_address())
        link_resp = await pay.client.post(
            "/v1/pay/links",
            json={"title": "Coffee", "amount_mode": "fixed", "fiat_amount": "1.25", "slug": "mn-coffee"},
            headers=bearer(seed.api_key),
        )
        assert link_resp.status_code == 201, link_resp.text
        sess_resp = await pay.client.post("/v1/pay/links/public/mn-coffee/sessions", json={})
        assert sess_resp.status_code == 201, sess_resp.text
        session = sess_resp.json()
        assert session["network"] == MAINNET
        txid = _tx("mn-link-payment")
        engine.add_utxo(session["deposit_address"], txid, session["quoted_sompi"], daa=STUB_DAA + 1)
        polled = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        assert polled.status_code == 200, polled.text
        body = polled.json()
        assert body["display_state"] == "confirmed", body
        receipt = await _assert_mainnet_receipt(pay, txid)
        assert body["receipt"] == receipt
    finally:
        _unwire_utxo_engine(pay)


async def test_mainnet_pos_charge_auto_confirm_issues_v2_receipt(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_to_mainnet(monkeypatch)
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    pay.app.dependency_overrides[get_l1_verifier] = lambda: network_aware_verifier
    try:
        seed = await seed_endpoint(sessionmaker, slug="mn-pos", address=_mainnet_address())
        owner = bearer(seed.api_key)
        pin = await pay.client.post("/v1/pos/pins", json={"label": "Counter", "pin": "7391"}, headers=owner)
        assert pin.status_code == 201, pin.text
        unlock = await pay.client.post("/v1/pos/unlock", json={"merchant_id": str(seed.merchant_id), "pin": "7391"})
        assert unlock.status_code == 200, unlock.text
        pos_auth = {"Authorization": f"Bearer {unlock.json()['pos_token']}"}
        charge_resp = await pay.client.post(
            "/v1/pos/charges", json={"fiat_amount": "2.50", "settlement_asset": "KAS"}, headers=pos_auth
        )
        assert charge_resp.status_code == 201, charge_resp.text
        charge = charge_resp.json()
        txid = _tx("mn-pos-payment")
        engine.add_utxo(charge["deposit_address"], txid, charge["quoted_sompi"], daa=STUB_DAA + 2)
        polled = await pay.client.get(f"/v1/pos/charges/{charge['session_id']}", headers=pos_auth)
        assert polled.status_code == 200, polled.text
        assert polled.json()["display_state"] == "confirmed", polled.text
        await _assert_mainnet_receipt(pay, txid)
    finally:
        _unwire_utxo_engine(pay)


async def test_mainnet_receipt_id_lookup_and_keys_without_key(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /v1/receipts/{id} serves signed receipts by their lookup id (the Kaspa txid). The Pay `rcpt_...`
    receipt_id names the itemized receipt returned with the session; it is not a /v1/receipts lookup id."""
    _switch_to_mainnet(monkeypatch)
    engine = FakeUtxoEngine()
    _wire_utxo_engine(pay, engine)
    pay.app.dependency_overrides[get_l1_verifier] = lambda: network_aware_verifier
    try:
        seed = await seed_endpoint(sessionmaker, slug="mn-rcpt", address=_mainnet_address())
        created = await pay.client.post(
            "/v1/pay/sessions",
            json={
                "merchant_id": str(seed.merchant_id),
                "item_name": "Sticker",
                "amount_usd": "1.00",
                "settlement_asset": "KAS",
                "settlement_chain": "kaspa",
                "settlement_address": _mainnet_address(),
            },
            headers=bearer(seed.api_key),
        )
        assert created.status_code == 201, created.text
        session = created.json()
        txid = _tx("mn-rcpt-payment")
        engine.add_utxo(session["deposit_address"], txid, session["quoted_sompi"], daa=STUB_DAA + 1)
        polled = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
        body = polled.json()
        assert body["display_state"] == "confirmed", polled.text
        receipt = await _assert_mainnet_receipt(pay, txid)
        assert receipt["txid"] == txid
        assert body["itemized_receipt"] is not None
        assert body["itemized_receipt"]["receipt_id"] == body["receipt_id"]
        by_rcpt = await pay.client.get(f"/v1/receipts/{body['receipt_id']}")
        assert by_rcpt.status_code == 404
    finally:
        _unwire_utxo_engine(pay)


async def test_keys_well_known_without_receipt_key(pay: PayHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECEIPT_SIGNING_KEY", "")
    get_settings.cache_clear()
    resp = await pay.client.get("/.well-known/kasgate-keys.json")
    assert resp.status_code == 200
    assert resp.json()["receipt_signing_pubkey"] is None
    assert resp.json()["receipt_signing_pubkeys"] is None
