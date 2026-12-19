"""KasGate Pay checkout API (KCOS-19, testnet-10): sessions, strict quotes, confirm locking and red-team cases."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from kaspa import PrivateKey
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import pay_checkout
from app.bip340 import public_key_from_secret, verify_schnorr
from app.pay_checkout import (
    PAY_ADDRESSES_SOURCE,
    PayApiError,
    PaySession,
    active_quote_key,
    check_verification,
    get_l1_verifier,
    get_pay_network,
    get_payout_routers,
    parse_amount_usd,
    quote_sompi,
    receipt_endpoint_slug,
    receipt_request_sha256,
    sandbox_receipt_digest,
    sandbox_ref,
    sandbox_signing_secret,
    session_key,
    session_lock_key,
    session_settled_key,
    shim_validate_settlement_address,
    shim_verify_pay_l1_settlement,
    txid_in_ledger,
    txid_lock_key,
)
from app.pay_router import (
    DirectKasPayoutRouter,
    PayoutError,
    PayoutNetworkError,
    PayoutRecord,
    PayoutRouter,
    SandboxStablecoinBridgeRouter,
    SettlementEvidence,
    UnsupportedRailError,
    default_routers,
    select_router,
)
from app.payments import RpcUnavailableError
from app.proxy import lock_key as shared_tx_lock_key
from app.receipts import receipt_digest, receipt_redis_key
from tests.conftest import (
    MERCHANT_ADDRESS,
    MERCHANT_KEY,
    OTHER_ADDRESS,
    TREASURY,
    Seed,
    SettingsOverride,
    StubEngine,
    StubOracle,
    bearer,
    seed_endpoint,
)
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX
from tests.test_operator_statement_api import add_prepaid, add_settlement

# EIP-55 reference vector: lower-case input, checksummed canonical output (PR #90 returns the EIP-55 form).
EVM_INPUT = "0x5aaeb6053f3e94c9b9a09f33669435e7ef1beaed"
EVM_ADDRESS = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"
SOLANA_ADDRESS = "So11111111111111111111111111111111111111112"
TRON_ADDRESS = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
MAINNET_ADDRESS = MERCHANT_KEY.to_address("mainnet").to_string()
SANDBOX_PUBKEY_HEX = public_key_from_secret(sandbox_signing_secret(bytes.fromhex(TEST_RECEIPT_SECRET_HEX))).hex()
STUB_DAA = 1_000_000

# (asset, chain, address sent, canonical address stored)
STABLE_RAILS: list[tuple[str, str, str, str]] = [
    ("USDC", "base", EVM_INPUT, EVM_ADDRESS),
    ("USDC", "solana", SOLANA_ADDRESS, SOLANA_ADDRESS),
    ("USDT", "bnb", EVM_ADDRESS, EVM_ADDRESS),
    ("USDT", "base", EVM_INPUT, EVM_ADDRESS),
    ("USDT", "solana", SOLANA_ADDRESS, SOLANA_ADDRESS),
]
# Mainnet Beta: only USDC on Base is a live stablecoin rail; the other four are coming soon (refused for new sessions).
LIVE_STABLE_RAILS: list[tuple[str, str, str, str]] = [
    r for r in STABLE_RAILS if (r[0], r[1]) in {("USDC", "base"), ("USDT", "bnb"), ("USDT", "solana")}
]
COMING_SOON_RAILS: list[tuple[str, str, str, str]] = [r for r in STABLE_RAILS if (r[0], r[1]) == ("USDT", "base")]


def _tx(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


# ---------------------------------------------------------------- doubles


@dataclass(frozen=True)
class FakeVerification:
    """Same fields as app.pay_addresses.L1SettlementVerification (PR #90) plus min_block_daa_score."""

    verified: bool
    txid: str
    paid_sompi: int
    expected_address: str
    confirmations_or_accepted: bool
    reason: str
    min_block_daa_score: int | None = None


@dataclass
class FakeChain:
    """Stands in for verify_pay_l1_settlement (PR #90 semantics: report, never raise): txid -> (address, sompi, daa)."""

    accepted: dict[str, tuple[str, int, int | None]] = field(default_factory=dict)
    error: Exception | None = None
    reason: str | None = None
    delay: float = 0.0
    calls: list[str] = field(default_factory=list)
    locked_at_call: list[tuple[bool, bool]] = field(default_factory=list)
    on_call: Callable[[str], Awaitable[None]] | None = None
    redis: Any = None
    network: str = "kaspa:testnet-10"

    async def __call__(
        self,
        txid: str,
        *,
        expected_address: str,
        min_amount_sompi: int,
        kaspa_engine: Any,
        expected_network: str = "kaspa:testnet-10",
    ) -> FakeVerification:
        self.calls.append(txid)
        if self.redis is not None:
            self.locked_at_call.append(
                (
                    await self.redis.get(txid_lock_key(txid)) is not None,
                    await self.redis.get(shared_tx_lock_key(txid)) is not None,
                )
            )
        if self.on_call is not None:
            await self.on_call(txid)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error

        def result(reason: str, paid: int = 0, daa: int | None = None) -> FakeVerification:
            return FakeVerification(reason == "verified", txid, paid, expected_address, paid > 0, reason, daa)

        if self.reason is not None:
            return result(self.reason)
        assert expected_network == self.network
        seen = self.accepted.get(txid)
        if seen is None or seen[0] != expected_address:
            return result("tx_not_found")
        _, amount, daa = seen
        if amount < min_amount_sompi:
            return result("underpaid", amount, daa)
        return result("verified", amount, daa)


@dataclass
class CountingRouter:
    inner: PayoutRouter
    executions: list[str] = field(default_factory=list)
    fail_next: bool = False

    @property
    def name(self) -> str:
        return self.inner.name

    def supports(self, asset: str, chain: str) -> bool:
        return self.inner.supports(asset, chain)

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord:
        if self.fail_next:
            self.fail_next = False
            raise PayoutError("payout_failed", "bridge down")
        self.executions.append(evidence.session_id)
        return await self.inner.execute(evidence)


@dataclass
class PayHarness:
    app: FastAPI
    client: httpx.AsyncClient
    redis: Any
    chain: FakeChain
    routers: tuple[CountingRouter, CountingRouter]
    oracle: StubOracle
    engine: StubEngine

    @property
    def executions(self) -> int:
        return sum(len(r.executions) for r in self.routers)

    def use_network(self, network: str) -> None:
        self.app.dependency_overrides[get_pay_network] = lambda: network
        self.chain.network = network

    async def create(self, headers: dict[str, str] | None = None, **overrides: Any) -> dict[str, Any]:
        response = await self.client.post("/v1/pay/sessions", json=session_body(**overrides), headers=headers)
        assert response.status_code == 201, response.text
        data: dict[str, Any] = response.json()
        return data

    async def confirm(self, session_id: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(f"/v1/pay/sessions/{session_id}/confirm", json=body)

    def pay(self, session: dict[str, Any], label: str, amount: int | None = None, daa: int | None = STUB_DAA) -> str:
        txid = _tx(label)
        paid = session["quoted_sompi"] if amount is None else amount
        self.chain.accepted[txid] = (session["deposit_address"], paid, daa)
        return txid


def session_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "merchant_id": "acme-shop",
        "item_name": "Sticker pack",
        "sku": "STK-1",
        "amount_usd": "12.50",
        "settlement_asset": "KAS",
        "settlement_chain": "kaspa",
        "settlement_address": MERCHANT_ADDRESS,
        "origin_url": "https://shop.example/checkout",
    }
    body.update(overrides)
    return {k: v for k, v in body.items() if v is not None}


@pytest_asyncio.fixture(loop_scope="session")
async def pay(
    app: FastAPI,
    client: httpx.AsyncClient,
    redis: Any,
    stub_oracle: StubOracle,
    stub_engine: StubEngine,
    override_settings: SettingsOverride,
) -> AsyncIterator[PayHarness]:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    stub_engine.virtual_daa_score_value = STUB_DAA
    chain = FakeChain(redis=redis)
    routers = (CountingRouter(DirectKasPayoutRouter()), CountingRouter(SandboxStablecoinBridgeRouter()))
    app.dependency_overrides[get_l1_verifier] = lambda: chain
    app.dependency_overrides[get_payout_routers] = lambda: routers
    yield PayHarness(
        app=app, client=client, redis=redis, chain=chain, routers=routers, oracle=stub_oracle, engine=stub_engine
    )
    for dep in (get_l1_verifier, get_payout_routers, get_pay_network):
        app.dependency_overrides.pop(dep, None)


def _verify_receipt(receipt: dict[str, Any], pubkey: str = TEST_RECEIPT_PUBKEY_HEX) -> bool:
    fields = {k: v for k, v in receipt.items() if k != "gateway_signature"}
    return receipt["scheme"] == "kasgate-receipt-v1" and verify_schnorr(
        receipt_digest(fields), bytes.fromhex(pubkey), bytes.fromhex(receipt["gateway_signature"])
    )


def _verify_sandbox_receipt(receipt: dict[str, Any], pubkey: str = SANDBOX_PUBKEY_HEX) -> bool:
    fields = {k: v for k, v in receipt.items() if k != "gateway_signature"}
    return verify_schnorr(
        sandbox_receipt_digest(fields), bytes.fromhex(pubkey), bytes.fromhex(receipt["gateway_signature"])
    )


# ---------------------------------------------------------------- config


@pytest.mark.parametrize("demo", [True, False])
async def test_retired_tron_rail_is_refused_for_new_sessions(pay: PayHarness, demo: bool) -> None:
    # USDT on TRC20 (tron:usdt) is retired at launch: new checkout sessions on it are refused.
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(
            demo=demo, settlement_asset="USDT", settlement_chain="trc20", settlement_address=TRON_ADDRESS
        ),
    )
    assert (response.status_code, response.json()["error"]) == (422, "unsupported_rail")


@pytest.mark.parametrize("demo", [True, False])
@pytest.mark.parametrize(("asset", "chain", "address", "canonical"), COMING_SOON_RAILS)
async def test_coming_soon_rails_are_refused_for_new_sessions(
    pay: PayHarness, asset: str, chain: str, address: str, canonical: str, demo: bool
) -> None:
    # Mainnet Beta: USDT on BNB, Base and Solana are coming soon. New sessions on them get the
    # same 422 unsupported_rail as the web checkout, in any case or with surrounding whitespace, demo or not.
    for sent_asset, sent_chain in [(asset, chain), (asset.lower(), chain.upper()), (f" {asset} ", f" {chain} ")]:
        response = await pay.client.post(
            "/v1/pay/sessions",
            json=session_body(
                demo=demo, settlement_asset=sent_asset, settlement_chain=sent_chain, settlement_address=address
            ),
        )
        assert response.status_code == 422, response.text
        body = response.json()
        assert body["error"] == "unsupported_rail"
        expected = (
            f"{asset.lower()}:{chain.lower()} is coming soon; "
            "use kas:kaspa (Direct KAS), usdc:base, usdt:bnb, or usdt:solana"
        )
        assert body["message"] == expected


@pytest.mark.parametrize("demo", [True, False])
@pytest.mark.parametrize(
    ("asset", "chain"), [("USDC", "solana"), ("usdc", "SOLANA"), (" USDC ", " solana "), ("SOLANA", "usdc")]
)
async def test_usdc_on_solana_is_removed_like_tron(pay: PayHarness, asset: str, chain: str, demo: bool) -> None:
    # USDC on Base is the only USDC rail: USDC on Solana gets the same 422 unsupported_rail as retired Tron.
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(demo=demo, settlement_asset=asset, settlement_chain=chain, settlement_address=SOLANA_ADDRESS),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "unsupported_rail"
    assert "no longer offered" in response.json()["message"]


@pytest.mark.parametrize("demo", [True, False])
@pytest.mark.parametrize(
    ("asset", "chain"),
    [
        ("KUSDT", "kaspa"),
        ("kusdt", "KASPA"),
        (" kaspa ", "kusdt"),
        ("KASPA", " KUSDT "),
        ("kusdt", "kaspa"),
        ("KUSDT", "kaspa "),
    ],
)
async def test_kusdt_on_kaspa_is_refused_as_coming_soon(pay: PayHarness, asset: str, chain: str, demo: bool) -> None:
    # kUSDT on Kaspa L1 is an experimental coming-soon payout: same 422 unsupported_rail as the USDT coming-soon rails.
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(
            demo=demo, settlement_asset=asset, settlement_chain=chain, settlement_address=MERCHANT_ADDRESS
        ),
    )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "error": "unsupported_rail",
        "message": (
            "kusdt:kaspa (kUSDT on Kaspa L1) is coming soon; "
            "use kas:kaspa (Direct KAS), usdc:base, usdt:bnb, or usdt:solana"
        ),
    }


async def test_live_rails_still_open_sessions_next_to_coming_soon_refusal(pay: PayHarness) -> None:
    kas = await pay.client.post("/v1/pay/sessions", json=session_body())
    assert kas.status_code == 201, kas.text
    usdc = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(demo=True, settlement_asset="USDC", settlement_chain="base", settlement_address=EVM_INPUT),
    )
    assert usdc.status_code == 201, usdc.text


async def test_config_reports_tn10_rails(pay: PayHarness) -> None:
    response = await pay.client.get("/v1/pay/config")
    assert response.status_code == 200
    data = response.json()
    assert data["network"] == "kaspa:testnet-10"
    assert data["sandbox_enabled"] is True
    assert data["script_url"] == "https://kasgate.app/pay/v1/auto.js"
    assert data["kas_usd_rate"] == "0.12500000"
    assert data["kas_usd_rate_source"] == "oracle"
    # Live rails only: the coming-soon USDT rails are not reported as supported.
    assert data["supported_rails"] == ["kas:kaspa", "usdc:base", "usdt:bnb", "usdt:solana"]


async def test_config_script_url_uses_configured_web_origin(
    pay: PayHarness, override_settings: SettingsOverride
) -> None:
    override_settings(kasgate_public_origin="https://testnet.kasgate.app/")
    data = (await pay.client.get("/v1/pay/config")).json()
    assert data["script_url"] == "https://testnet.kasgate.app/pay/v1/auto.js"
    assert data["supported_rails"] == ["kas:kaspa", "usdc:base", "usdt:bnb", "usdt:solana"]


async def test_config_script_url_ignores_non_http_web_origin(
    pay: PayHarness, override_settings: SettingsOverride
) -> None:
    override_settings(kasgate_public_origin="testnet.kasgate.app")
    data = (await pay.client.get("/v1/pay/config")).json()
    assert data["script_url"] == "https://kasgate.app/pay/v1/auto.js"


async def test_config_falls_back_when_oracle_down(pay: PayHarness) -> None:
    pay.oracle.rate = None
    data = (await pay.client.get("/v1/pay/config")).json()
    assert data["kas_usd_rate_source"] == "fallback"
    assert Decimal(data["kas_usd_rate"]) > 0


# ---------------------------------------------------------------- kaspa:mainnet (live Pay, sandbox refused)

# v0 (Schnorr) and v1 (ECDSA) mainnet addresses: the merchant's payout address and the buyer's refund address.
MAINNET_ECDSA_ADDRESS = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr"
MAINNET_REFUND_ADDRESS = PrivateKey("0e" * 32).to_address("mainnet").to_string()


async def test_config_on_mainnet_is_live_without_sandbox(pay: PayHarness) -> None:
    pay.use_network("kaspa:mainnet")
    response = await pay.client.get("/v1/pay/config")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["network"] == "kaspa:mainnet"
    assert data["sandbox_enabled"] is False
    assert data["supported_rails"] == ["kas:kaspa", "usdc:base", "usdt:bnb", "usdt:solana"]


async def test_pay_refuses_networks_it_does_not_run_on(pay: PayHarness) -> None:
    pay.use_network("kaspa:testnet-11")
    response = await pay.client.get("/v1/pay/config")
    assert (response.status_code, response.json()["error"]) == (403, "pay_network_unsupported")
    response = await pay.client.post("/v1/pay/sessions", json=session_body())
    assert (response.status_code, response.json()["error"]) == (403, "pay_network_unsupported")
    response = await pay.client.get("/v1/pay/sessions/pay_" + "0" * 32)
    assert (response.status_code, response.json()["error"]) == (403, "pay_network_unsupported")


@pytest.mark.parametrize("address", [MAINNET_ADDRESS, MAINNET_ECDSA_ADDRESS], ids=["v0-schnorr", "v1-ecdsa"])
async def test_mainnet_direct_kas_checkout_settles_on_l1(pay: PayHarness, address: str) -> None:
    pay.use_network("kaspa:mainnet")
    session = await pay.create(settlement_address=address, customer_refund_address=MAINNET_REFUND_ADDRESS)
    assert session["network"] == "kaspa:mainnet"
    assert session["deposit_address"] == address == session["settlement_address"]
    assert session["customer_refund_address"] == MAINNET_REFUND_ADDRESS
    assert session["demo"] is False
    fetched = await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")
    assert fetched.status_code == 200 and fetched.json()["network"] == "kaspa:mainnet"
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "mainnet-" + address[-6:])})
    assert response.status_code == 200, response.text
    settled = response.json()
    assert (settled["status"], settled["settlement_kind"]) == ("settled", "l1")
    assert settled["payout"]["network"] == "kaspa:mainnet"
    assert (settled["payout"]["router"], settled["payout"]["status"]) == ("direct-kas-l1", "settled_l1")
    assert pay.chain.calls  # verified on L1 against the mainnet network


async def test_mainnet_refuses_cross_network_addresses(pay: PayHarness) -> None:
    pay.use_network("kaspa:mainnet")
    response = await pay.client.post("/v1/pay/sessions", json=session_body(settlement_address=MERCHANT_ADDRESS))
    assert (response.status_code, response.json()["error"]) == (422, "testnet_address_rejected")
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(settlement_address=MAINNET_ADDRESS, customer_refund_address=OTHER_ADDRESS),
    )
    assert (response.status_code, response.json()["error"]) == (422, "invalid_customer_refund_address")
    assert pay.executions == 0


async def test_mainnet_refuses_every_sandbox_path(pay: PayHarness) -> None:
    pay.use_network("kaspa:mainnet")
    response = await pay.client.post(
        "/v1/pay/sessions", json=session_body(settlement_address=MAINNET_ADDRESS, demo=True, amount_usd="1.00")
    )
    assert (response.status_code, response.json()["error"]) == (403, "sandbox_forbidden")
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(settlement_asset="USDC", settlement_chain="base", settlement_address=EVM_ADDRESS, demo=True),
    )
    assert (response.status_code, response.json()["error"]) == (403, "sandbox_forbidden")
    live = await pay.create(settlement_address=MAINNET_ADDRESS)
    response = await pay.confirm(live["session_id"], {"sandbox_simulate": True})
    assert (response.status_code, response.json()["error"]) == (403, "sandbox_simulate_forbidden")
    assert pay.executions == 0
    assert pay.chain.calls == []


async def test_mainnet_live_usdc_base_needs_a_mainnet_refund_address(pay: PayHarness) -> None:
    pay.use_network("kaspa:mainnet")
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(
            settlement_asset="USDC",
            settlement_chain="base",
            settlement_address=EVM_ADDRESS,
            customer_refund_address=OTHER_ADDRESS,
        ),
    )
    assert (response.status_code, response.json()["error"]) == (422, "invalid_customer_refund_address")


async def test_tn10_pay_behaviour_is_unchanged(pay: PayHarness) -> None:
    data = (await pay.client.get("/v1/pay/config")).json()
    assert (data["network"], data["sandbox_enabled"]) == ("kaspa:testnet-10", True)
    response = await pay.client.post("/v1/pay/sessions", json=session_body(settlement_address=MAINNET_ADDRESS))
    assert (response.status_code, response.json()["error"]) == (422, "mainnet_address_rejected")
    response = await pay.client.post("/v1/pay/sessions", json=session_body(settlement_address=MAINNET_ECDSA_ADDRESS))
    assert (response.status_code, response.json()["error"]) == (422, "mainnet_address_rejected")
    demo = await pay.create(demo=True, amount_usd="1.00")
    assert demo["network"] == "kaspa:testnet-10" and demo["deposit_address"].startswith("kaspatest:")
    response = await pay.confirm(demo["session_id"], {"sandbox_simulate": True})
    assert response.status_code == 200 and response.json()["settlement_kind"] == "sandbox_simulated"


# ---------------------------------------------------------------- sessions


async def test_create_direct_kas_session_is_non_custodial(pay: PayHarness) -> None:
    session = await pay.create()
    assert session["session_id"].startswith("pay_") and len(session["session_id"]) == 36
    assert session["status"] == "pending"
    assert session["network"] == "kaspa:testnet-10"
    assert session["deposit_address"] == MERCHANT_ADDRESS == session["settlement_address"]
    assert session["amount_usd"] == "12.50"
    assert 1 <= session["quoted_sompi"] - 10_000_000_000 <= 999_999  # $12.50 / $0.125 = 100 KAS + payment-id nonce
    assert session["merchant_authenticated"] is False
    assert session["created_at_daa"] == STUB_DAA
    assert session["rail"] == "kas:kaspa"
    assert session["payout"] is None and session["receipt"] is None
    created = datetime.fromisoformat(session["created_at"])
    assert datetime.fromisoformat(session["expires_at"]) - created == timedelta(seconds=900)
    ttl = await pay.redis.ttl(session_key(session["session_id"]))
    assert 900 < ttl <= 900 + 3600


async def test_each_session_gets_a_random_payment_id_nonce(pay: PayHarness) -> None:
    quotes = [(await pay.create())["quoted_sompi"] - 10_000_000_000 for _ in range(8)]
    assert all(1 <= q <= 999_999 for q in quotes)
    assert len(set(quotes)) > 1


async def test_created_at_daa_is_none_when_engine_cannot_tell(pay: PayHarness) -> None:
    pay.engine.virtual_daa_error = RpcUnavailableError("node down")
    assert (await pay.create())["created_at_daa"] is None


@pytest.mark.parametrize(("asset", "chain", "address", "canonical"), LIVE_STABLE_RAILS)
async def test_stablecoin_sessions_are_never_custodial(
    pay: PayHarness, asset: str, chain: str, address: str, canonical: str
) -> None:
    # Wave 4C: a demo stablecoin session is a TN10 sandbox simulation (the treasury is a display placeholder that a
    # txid can never settle); a live one is the non-custodial swap flow (usdc:base / usdt:trc20 only, merchant key).
    session = await pay.create(
        demo=True, settlement_asset=asset.lower(), settlement_chain=chain.upper(), settlement_address=address
    )
    assert session["settlement_asset"] == asset and session["settlement_chain"] == chain
    assert session["settlement_address"] == canonical
    assert session["deposit_address"] == TREASURY and session["stablecoin_settlement"] is None
    assert session["rail"] == f"{asset.lower()}:{chain}"
    txid = pay.pay(session, f"custodial-{asset}-{chain}")
    refused = await pay.confirm(session["session_id"], {"txid": txid})
    assert (refused.status_code, refused.json()["error"]) == (422, "stablecoin_sandbox_only")
    assert pay.chain.calls == [] and await pay.redis.get(txid_lock_key(txid)) is None
    live = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(settlement_asset=asset, settlement_chain=chain, settlement_address=address),
    )
    live_rails = {("USDC", "base"), ("USDT", "bnb"), ("USDT", "solana"), ("USDT", "trc20")}
    expected = (401, "merchant_auth_required") if (asset, chain) in live_rails else None
    assert (live.status_code, live.json()["error"]) == (expected or (422, "stablecoin_rail_not_live"))


@pytest.mark.parametrize(
    "amount",
    [
        12.5,
        12,
        True,
        None,
        "12.345",
        "-1.00",
        "+1.00",
        "0.00",
        "0",
        "10000.01",
        "99999.99",
        "NaN",
        "nan",
        "Infinity",
        "1e3",
        "1E2",
        " 1.00",
        "1.00 ",
        "01.00",
        "1,000.00",
        "1.",
        ".50",
        "",
        "0x10",
        "١٢",
    ],
)
async def test_create_rejects_non_strict_amounts(pay: PayHarness, amount: Any) -> None:
    body = session_body()
    body["amount_usd"] = amount
    if amount is None:
        del body["amount_usd"]
    response = await pay.client.post("/v1/pay/sessions", json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"] in {"invalid_request", "invalid_amount_usd", "amount_out_of_range"}


@pytest.mark.parametrize("amount", ["0.49", "250.01", "0.01", "10000.00"])
async def test_demo_amount_bounds(pay: PayHarness, amount: str) -> None:
    response = await pay.client.post("/v1/pay/sessions", json=session_body(amount_usd=amount, demo=True))
    assert (response.status_code, response.json()["error"]) == (422, "amount_out_of_range")


@pytest.mark.parametrize("amount", ["0.50", "250.00", "1", "99.9"])
async def test_demo_amount_bounds_inclusive(pay: PayHarness, amount: str) -> None:
    session = await pay.create(amount_usd=amount, demo=True)
    assert session["amount_usd"] == format(Decimal(amount).quantize(Decimal("0.01")), "f")
    assert session["demo"] is True


async def test_full_range_edges(pay: PayHarness) -> None:
    session = await pay.create(amount_usd="10000.00")
    assert 1 <= session["quoted_sompi"] - 8_000_000_000_000 <= 999_999
    pay.oracle.rate = Decimal("0.04")
    assert 1 <= (await pay.create(amount_usd="0.01"))["quoted_sompi"] - 25_000_000 <= 999_999


async def test_amount_below_kaspa_min_output_is_refused(pay: PayHarness) -> None:
    response = await pay.client.post("/v1/pay/sessions", json=session_body(amount_usd="0.01"))
    assert (response.status_code, response.json()["error"]) == (422, "amount_below_min_output")


def test_quote_is_decimal_and_rounds_up() -> None:
    assert quote_sompi(Decimal("0.10"), Decimal("0.3")) == 33_333_334
    assert quote_sompi(Decimal("1.00"), Decimal("0.125")) == 800_000_000
    assert parse_amount_usd("7.5", demo=False) == Decimal("7.50")


@pytest.mark.parametrize(
    ("asset", "chain", "address"),
    [
        ("KAS", "kaspa", MAINNET_ADDRESS),
        ("KAS", "kaspa", "kaspatest:qqqq"),
        ("KAS", "kaspa", EVM_ADDRESS),
        ("USDC", "base", "0x123"),
        ("USDC", "base", "0x" + "0" * 40),
        ("USDC", "base", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD"),  # bad EIP-55 checksum
        ("USDT", "trc20", TRON_ADDRESS[:-1] + ("u" if TRON_ADDRESS[-1] != "u" else "v")),
        ("USDT", "trc20", EVM_ADDRESS),
        ("USDC", "solana", "0OIl" * 9),
        ("USDC", "bnb", EVM_ADDRESS),
        ("BTC", "bitcoin", "bc1qxyz"),
        ("USDT", "ethereum", EVM_ADDRESS),
    ],
)
async def test_create_rejects_bad_settlement_targets(pay: PayHarness, asset: str, chain: str, address: str) -> None:
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(settlement_asset=asset, settlement_chain=chain, settlement_address=address),
    )
    assert response.status_code == 422, response.text
    assert set(response.json()) == {"error", "message"}


@pytest.mark.parametrize(
    "extra",
    [
        {"quoted_sompi": 1},
        {"deposit_address": OTHER_ADDRESS},
        {"session_id": "pay_" + "1" * 32},
        {"status": "settled"},
        {"kas_usd_rate": "1000"},
        {"merchant_authenticated": True},
        {"created_at_daa": 0},
    ],
)
async def test_create_rejects_extra_fields_without_echo(pay: PayHarness, extra: dict[str, Any]) -> None:
    response = await pay.client.post("/v1/pay/sessions", json={**session_body(), **extra})
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid_request"
    assert set(body) == {"error", "message"}
    assert OTHER_ADDRESS not in response.text


async def test_create_rejects_bad_origin_and_control_chars(pay: PayHarness) -> None:
    for overrides in (
        {"origin_url": "javascript:alert(1)"},
        {"origin_url": "https://shop.example/a b"},
        {"item_name": "bad\nname"},
        {"merchant_id": "../../etc"},
        {"merchant_id": "x" * 200},
        {"demo": "true"},
    ):
        response = await pay.client.post("/v1/pay/sessions", json=session_body(**overrides))
        assert response.status_code == 422, overrides


async def test_invalid_json_is_400_and_non_object_is_422(pay: PayHarness) -> None:
    response = await pay.client.post("/v1/pay/sessions", content=b"{not json")
    assert (response.status_code, response.json()["error"]) == (400, "invalid_json")
    assert (await pay.client.post("/v1/pay/sessions", json=[session_body()])).status_code == 422


async def test_deeply_nested_json_is_400_not_500(pay: PayHarness) -> None:
    nested = b"[" * 8000
    response = await pay.client.post("/v1/pay/sessions", content=nested)
    assert (response.status_code, response.json()["error"]) == (400, "invalid_json")
    session = await pay.create(demo=True)
    response = await pay.client.post(
        f"/v1/pay/sessions/{session['session_id']}/confirm", content=b'{"txid":' + b"[" * 4000
    )
    assert response.status_code == 400


async def test_oversized_body_is_413(pay: PayHarness) -> None:
    big = session_body(item_name="x" * 9000)
    response = await pay.client.post("/v1/pay/sessions", json=big)
    assert (response.status_code, response.json()["error"]) == (413, "payload_too_large")


async def test_chunked_oversized_body_without_content_length_is_413(pay: PayHarness) -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b'{"merchant_id": "acme-shop", "item_name": "'
        for _ in range(10):
            yield b"x" * 1024
        yield b'"}'

    request = pay.client.build_request("POST", "/v1/pay/sessions", content=chunks())
    assert "content-length" not in request.headers
    response = await pay.client.send(request)
    assert (response.status_code, response.json()["error"]) == (413, "payload_too_large")


async def test_session_responses_are_no_store(pay: PayHarness) -> None:
    created = await pay.client.post("/v1/pay/sessions", json=session_body(demo=True))
    assert created.headers["cache-control"] == "no-store"
    session_id = created.json()["session_id"]
    fetched = await pay.client.get(f"/v1/pay/sessions/{session_id}")
    assert fetched.headers["cache-control"] == "no-store"
    confirmed = await pay.confirm(session_id, {"sandbox_simulate": True})
    assert confirmed.status_code == 200 and confirmed.headers["cache-control"] == "no-store"
    rejected = await pay.confirm(session_id, {"sandbox_simulate": True})
    assert rejected.status_code == 409 and rejected.headers["cache-control"] == "no-store"
    missing = await pay.client.get("/v1/pay/sessions/pay_" + "0" * 32)
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-store"


async def test_oracle_down_refuses_real_sessions_but_demo_uses_fallback(pay: PayHarness) -> None:
    pay.oracle.rate = None
    response = await pay.client.post("/v1/pay/sessions", json=session_body())
    assert (response.status_code, response.json()["error"]) == (503, "oracle_unavailable")
    session = await pay.create(demo=True)
    assert session["kas_usd_rate_source"] == "fallback"
    assert 1 <= session["quoted_sompi"] - 12_500_000_000 <= 999_999  # $12.50 / $0.10


async def test_quote_is_immutable_server_side(pay: PayHarness) -> None:
    session = await pay.create()
    pay.oracle.rate = Decimal("10")
    again = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert again["quoted_sompi"] == session["quoted_sompi"]
    assert again["kas_usd_rate"] == "0.12500000"


@pytest.mark.parametrize(
    "session_id",
    [
        "pay_" + "0" * 32,
        "pay_" + "A" * 32,
        "pay_" + "0" * 31,
        "pay_" + "0" * 33,
        "pay_%2A",
        "*",
        "pay_..%2F..%2Fx",
        "kasgate:pay:session:x",
        "x" * 400,
    ],
)
async def test_unknown_or_injected_session_ids_are_404(pay: PayHarness, session_id: str) -> None:
    await pay.redis.set("kasgate:pay:session:*", "{}")
    response = await pay.client.get(f"/v1/pay/sessions/{session_id}")
    assert response.status_code == 404
    response = await pay.confirm(session_id, {"sandbox_simulate": True})
    assert response.status_code == 404


# ---------------------------------------------------------------- merchant authentication (H2)


async def test_unauthenticated_merchant_id_gets_unverified_receipt_slug(pay: PayHarness) -> None:
    session = await pay.create(merchant_id="victim-shop")
    assert session["merchant_authenticated"] is False
    settled = (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "victim")})).json()
    assert settled["receipt"]["endpoint_slug"] == "pay-unverified/victim-shop"
    assert _verify_receipt(settled["receipt"])


async def test_merchant_api_key_authenticates_its_own_merchant_id(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    seed = await seed_endpoint(sessionmaker, slug="pay-auth")
    session = await pay.create(headers=bearer(seed.api_key), merchant_id=str(seed.merchant_id))
    assert session["merchant_authenticated"] is True
    settled = (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "authed")})).json()
    assert settled["receipt"]["endpoint_slug"] == f"pay/{seed.merchant_id}"
    assert _verify_receipt(settled["receipt"])


async def test_bad_or_foreign_api_keys_are_refused(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    seed = await seed_endpoint(sessionmaker, slug="pay-auth2")
    response = await pay.client.post(
        "/v1/pay/sessions", json=session_body(merchant_id="victim-shop"), headers=bearer(seed.api_key)
    )
    assert (response.status_code, response.json()["error"]) == (403, "merchant_id_mismatch")
    response = await pay.client.post(
        "/v1/pay/sessions", json=session_body(merchant_id=str(seed.merchant_id)), headers=bearer("kg_" + "x" * 40)
    )
    assert (response.status_code, response.json()["error"]) == (401, "invalid_api_key")
    response = await pay.client.post(
        "/v1/pay/sessions", json=session_body(merchant_id=str(seed.merchant_id)), headers={"Authorization": "Basic x"}
    )
    assert response.status_code == 401


def _session_model(**overrides: Any) -> PaySession:
    values: dict[str, Any] = {
        "session_id": "pay_" + "1" * 32,
        "status": "pending",
        "network": "kaspa:testnet-10",
        "merchant_id": "victim-shop",
        "merchant_authenticated": False,
        "item_name": "Sticker pack",
        "sku": "STK-1",
        "origin_url": "https://shop.example/checkout",
        "amount_usd": "12.50",
        "quoted_sompi": 10_000_000_123,
        "kas_usd_rate": "0.12500000",
        "kas_usd_rate_source": "oracle",
        "settlement_asset": "KAS",
        "settlement_chain": "kaspa",
        "settlement_address": MERCHANT_ADDRESS,
        "rail": "kas:kaspa",
        "deposit_address": MERCHANT_ADDRESS,
        "demo": False,
        "created_at": "2026-12-11T10:00:00.000Z",
        "created_at_daa": STUB_DAA,
        "expires_at": "2026-12-11T10:15:00.000Z",
    }
    values.update(overrides)
    return PaySession(**values)


@pytest.mark.parametrize(
    "change",
    [
        {"merchant_authenticated": True},
        {"demo": True},
        {"kas_usd_rate": "0.13000000"},
        {"settlement_address": OTHER_ADDRESS},
        {"amount_usd": "12.51"},
        {"quoted_sompi": 10_000_000_124},
        {"merchant_id": "acme-shop"},
        {"origin_url": "https://evil.example/"},
        {"item_name": "Other"},
    ],
)
def test_request_sha256_commits_to_quote_and_auth_state(change: dict[str, Any]) -> None:
    assert receipt_request_sha256(_session_model()) != receipt_request_sha256(_session_model(**change))


def test_receipt_endpoint_slugs() -> None:
    assert receipt_endpoint_slug(_session_model()) == "pay-unverified/victim-shop"
    assert receipt_endpoint_slug(_session_model(merchant_authenticated=True)) == "pay/victim-shop"
    assert receipt_endpoint_slug(_session_model(demo=True, merchant_authenticated=True)) == "pay-sandbox/victim-shop"


# ---------------------------------------------------------------- confirm: request shape


@pytest.mark.parametrize(
    "extra",
    [
        {"amount_usd": "0.01"},
        {"quoted_sompi": 1},
        {"settlement_address": OTHER_ADDRESS},
        {"settlement_asset": "USDT"},
        {"deposit_address": OTHER_ADDRESS},
        {"demo": True},
        {"status": "settled"},
    ],
)
async def test_confirm_rejects_tampering_fields(pay: PayHarness, extra: dict[str, Any]) -> None:
    session = await pay.create()
    txid = pay.pay(session, "tamper", amount=1)
    response = await pay.confirm(session["session_id"], {"txid": txid, **extra})
    assert (response.status_code, response.json()["error"]) == (422, "invalid_request")
    assert pay.chain.calls == []
    stored = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert stored == session


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"sandbox_simulate": False},
        {"txid": _tx("both"), "sandbox_simulate": True},
        {"txid": "zz"},
        {"txid": "g" * 64},
        {"txid": 123},
        {"txid": _tx("short")[:-1]},
        {"sandbox_simulate": "true"},
        {"sandbox_simulate": 1},
    ],
)
async def test_confirm_requires_exactly_one_valid_mode(pay: PayHarness, body: dict[str, Any]) -> None:
    session = await pay.create(demo=True)
    response = await pay.confirm(session["session_id"], body)
    assert response.status_code == 422, response.text
    assert pay.executions == 0


# ---------------------------------------------------------------- confirm: L1 settlement


async def test_confirm_with_l1_txid_settles_and_issues_verifiable_receipt(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "happy")
    response = await pay.confirm(session["session_id"], {"txid": txid.upper()})
    assert response.status_code == 200, response.text
    settled = response.json()
    assert settled["status"] == "settled"
    assert settled["txid"] == txid
    assert settled["settlement_kind"] == "l1"
    payout = settled["payout"]
    assert payout["router"] == "direct-kas-l1"
    assert payout["mode"] == "direct_kas"
    assert payout["status"] == "settled_l1"
    assert payout["payout_tx_ref"] == txid
    assert payout["payout_address"] == MERCHANT_ADDRESS
    assert payout["payout_amount_sompi"] == session["quoted_sompi"]
    assert payout["payout_amount_usd"] == "12.50"
    receipt = settled["receipt"]
    assert receipt["txid"] == txid
    assert receipt["key_id"] == TEST_RECEIPT_PUBKEY_HEX
    assert receipt["endpoint_slug"] == "pay-unverified/acme-shop"
    assert receipt["request_sha256"] == receipt_request_sha256(PaySession.model_validate(session))
    assert receipt["response_status"] == 200
    assert receipt["settled_at"] == settled["settled_at"]
    assert "payment_kind" not in receipt
    assert _verify_receipt(receipt)
    assert pay.chain.locked_at_call == [(True, True)]  # txid locked BEFORE verification
    lookup = await pay.client.get(f"/v1/receipts/{txid}")
    assert lookup.status_code == 200
    assert lookup.json() == receipt
    assert await pay.redis.ttl(txid_lock_key(txid)) == -1
    assert await pay.redis.ttl(shared_tx_lock_key(txid)) == -1
    assert 0 < await pay.redis.ttl(session_key(session["session_id"])) <= 86_400
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    assert await pay.redis.get(session_settled_key(session["session_id"])) == txid
    fetched = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert fetched == settled


async def test_tampered_receipt_does_not_verify(pay: PayHarness) -> None:
    session = await pay.create()
    settled = (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "tamper-receipt")})).json()
    forged = {**settled["receipt"], "endpoint_slug": "pay/acme-shop"}
    assert not _verify_receipt(forged)


async def test_replayed_txid_cannot_settle_a_second_session(pay: PayHarness) -> None:
    first = await pay.create()
    second = await pay.create()
    txid = pay.pay(first, "replay")
    assert (await pay.confirm(first["session_id"], {"txid": txid})).status_code == 200
    pay.chain.accepted[txid] = (second["deposit_address"], second["quoted_sompi"], STUB_DAA)
    response = await pay.confirm(second["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (409, "txid_already_used")
    assert pay.chain.calls == [txid]
    still = (await pay.client.get(f"/v1/pay/sessions/{second['session_id']}")).json()
    assert still["status"] == "pending"
    assert pay.executions == 1


async def test_cheaper_front_running_session_cannot_steal_a_txid(pay: PayHarness) -> None:
    victim = await pay.create(amount_usd="120.00")
    attacker = await pay.create(amount_usd="1.00")  # same merchant address, cheaper quote
    txid = pay.pay(victim, "front-run")
    stolen = await pay.confirm(attacker["session_id"], {"txid": txid})
    assert (stolen.status_code, stolen.json()["error"]) == (402, "l1_amount_mismatch")
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert pay.executions == 0
    assert (await pay.confirm(victim["session_id"], {"txid": txid})).status_code == 200


async def test_same_price_sessions_differ_by_payment_id_so_payments_do_not_cross(pay: PayHarness) -> None:
    first, second = await pay.create(), await pay.create()
    if first["quoted_sompi"] == second["quoted_sompi"]:  # 1 in 9999: force distinct nonces for the assertion
        second = await pay.create()
    txid = pay.pay(first, "cross")
    response = await pay.confirm(second["session_id"], {"txid": txid})
    assert response.status_code == 402
    assert (await pay.confirm(first["session_id"], {"txid": txid})).status_code == 200


async def test_txid_held_by_the_proxy_replay_lock_is_refused(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "proxy-owned")
    await pay.redis.set(shared_tx_lock_key(txid), "1", ex=600)
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (409, "txid_already_used")
    assert pay.chain.calls == []
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) == "1"


async def test_txid_with_an_existing_receipt_is_refused(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "receipted")
    await pay.redis.set(receipt_redis_key(txid), "{}")
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (409, "txid_already_used")


async def test_txid_already_in_settlements_is_refused(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    session = await pay.create()
    txid = pay.pay(session, "old-gateway-settlement")
    await add_settlement(sessionmaker, seeded, tx=txid, at=datetime.now(UTC))
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (409, "txid_already_used")
    assert pay.chain.calls == []
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None


async def test_txid_already_in_prepaid_deposits_is_refused(
    pay: PayHarness, sessionmaker: async_sessionmaker[AsyncSession], seeded: Seed
) -> None:
    session = await pay.create()
    txid = pay.pay(session, "old-prepaid-deposit")
    await add_prepaid(sessionmaker, seeded, tx=txid, at=datetime.now(UTC))
    async with sessionmaker() as db:  # leave the txid ONLY in prepaid_deposits
        await db.execute(
            text("UPDATE settlements SET tx_id = :other WHERE tx_id = :tx"), {"other": _tx("x"), "tx": txid}
        )
        await db.commit()
    assert await txid_in_ledger(sessionmaker, txid)
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (409, "txid_already_used")
    assert pay.chain.calls == []
    assert await pay.redis.get(txid_lock_key(txid)) is None


@pytest.mark.parametrize(
    ("setup", "status", "code"),
    [
        ("underpaid", 402, "l1_underpaid"),
        ("overpaid", 402, "l1_amount_mismatch"),
        ("wrong_address", 402, "l1_payment_not_found"),
        ("unconfirmed", 402, "l1_payment_not_found"),
        ("old_utxo", 402, "l1_tx_predates_session"),
        ("rpc_down", 503, "rpc_unavailable"),
        ("engine_error", 503, "rpc_unavailable"),
        ("rpc_raises", 503, "rpc_unavailable"),
        ("crash", 503, "rpc_unavailable"),
    ],
)
async def test_failed_verification_releases_locks_and_retry_succeeds(
    pay: PayHarness, setup: str, status: int, code: str
) -> None:
    session = await pay.create()
    txid = _tx(f"retry-{setup}")
    quoted = session["quoted_sompi"]
    if setup == "underpaid":
        pay.chain.accepted[txid] = (session["deposit_address"], quoted - 1, STUB_DAA)
    elif setup == "overpaid":
        pay.chain.accepted[txid] = (session["deposit_address"], quoted + 1, STUB_DAA)
    elif setup == "wrong_address":
        pay.chain.accepted[txid] = (OTHER_ADDRESS, quoted, STUB_DAA)
    elif setup == "old_utxo":
        pay.chain.accepted[txid] = (session["deposit_address"], quoted, STUB_DAA - 1)
    elif setup == "rpc_down":
        pay.chain.reason = "rpc_unavailable"
    elif setup == "engine_error":
        pay.chain.reason = "engine_error"
    elif setup == "rpc_raises":
        pay.chain.error = RpcUnavailableError("node down")
    elif setup == "crash":
        pay.chain.error = RuntimeError("boom")
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (status, code)
    assert pay.chain.locked_at_call == [(True, True)]
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    assert await pay.redis.get(session_settled_key(session["session_id"])) is None
    assert pay.executions == 0
    pay.chain.error = None
    pay.chain.reason = None
    pay.chain.accepted[txid] = (session["deposit_address"], quoted, STUB_DAA)
    retry = await pay.confirm(session["session_id"], {"txid": txid})
    assert retry.status_code == 200, retry.text
    assert pay.executions == 1


async def test_payment_in_a_later_block_than_session_creation_is_accepted(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "fresh", daa=STUB_DAA + 50)
    assert (await pay.confirm(session["session_id"], {"txid": txid})).status_code == 200


async def test_slow_verification_times_out_and_releases_locks(pay: PayHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pay_checkout, "VERIFY_TIMEOUT_SECONDS", 0.05)
    session = await pay.create()
    txid = pay.pay(session, "slow")
    pay.chain.delay = 1.0
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (503, "rpc_unavailable")
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None


async def test_concurrent_confirms_settle_and_pay_out_exactly_once(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "race")
    pay.chain.delay = 0.05
    responses = await asyncio.gather(*(pay.confirm(session["session_id"], {"txid": txid}) for _ in range(6)))
    statuses = sorted(r.status_code for r in responses)
    assert statuses.count(200) == 1
    assert set(statuses) <= {200, 409}
    assert pay.executions == 1
    assert len(pay.chain.calls) == 1


async def test_concurrent_confirms_with_two_txids_settle_once(pay: PayHarness) -> None:
    session = await pay.create()
    first, second = pay.pay(session, "race-a"), pay.pay(session, "race-b")
    pay.chain.delay = 0.05
    responses = await asyncio.gather(
        pay.confirm(session["session_id"], {"txid": first}), pay.confirm(session["session_id"], {"txid": second})
    )
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert pay.executions == 1


async def test_session_lock_expiry_during_slow_verify_still_settles_once(pay: PayHarness) -> None:
    session = await pay.create()
    slow, fast = pay.pay(session, "ttl-slow"), pay.pay(session, "ttl-fast")

    async def on_call(txid: str) -> None:
        if txid == slow:
            await pay.redis.delete(session_lock_key(session["session_id"]))  # the 120 s lock "expires" mid-verify
            await asyncio.sleep(0.2)

    pay.chain.on_call = on_call

    async def later() -> httpx.Response:
        await asyncio.sleep(0.05)
        return await pay.confirm(session["session_id"], {"txid": fast})

    first, second = await asyncio.gather(pay.confirm(session["session_id"], {"txid": slow}), later())
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    assert pay.executions == 1
    assert sorted(pay.chain.calls) == sorted([slow, fast])
    final = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert final["status"] == "settled"
    assert await pay.redis.get(session_settled_key(session["session_id"])) == final["txid"]


async def test_concurrent_sandbox_confirms_settle_once(pay: PayHarness) -> None:
    session = await pay.create(
        demo=True, settlement_asset="USDC", settlement_chain="base", settlement_address=EVM_ADDRESS
    )
    responses = await asyncio.gather(
        *(pay.confirm(session["session_id"], {"sandbox_simulate": True}) for _ in range(6))
    )
    assert sorted(r.status_code for r in responses).count(200) == 1
    assert pay.executions == 1


async def test_settled_session_cannot_be_confirmed_again(pay: PayHarness) -> None:
    session = await pay.create()
    assert (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "once")})).status_code == 200
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "twice")})
    assert (response.status_code, response.json()["error"]) == (409, "session_already_settled")
    assert pay.executions == 1


async def test_expired_session_is_410(pay: PayHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    session = await pay.create()
    txid = pay.pay(session, "late")
    expires = datetime.fromisoformat(session["expires_at"])
    monkeypatch.setattr(pay_checkout, "_now", lambda: expires + timedelta(seconds=1))
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (410, "session_expired")
    monkeypatch.setattr(pay_checkout, "_now", lambda: expires)
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert response.status_code == 410
    assert pay.chain.calls == []
    assert await pay.redis.get(txid_lock_key(txid)) is None


async def test_payout_failure_after_verification_keeps_txid_locked_and_resumes(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "payout-fail")
    pay.routers[0].fail_next = True
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (502, "payout_failed")
    assert await pay.redis.get(txid_lock_key(txid)) == session["session_id"]
    assert await pay.redis.ttl(txid_lock_key(txid)) == -1
    assert await pay.redis.get(session_settled_key(session["session_id"])) is None  # CAS guard released (L2)
    other = await pay.create()
    blocked = await pay.confirm(other["session_id"], {"txid": txid})
    assert (blocked.status_code, blocked.json()["error"]) == (409, "txid_already_used")
    retry = await pay.confirm(session["session_id"], {"txid": txid})
    assert retry.status_code == 200, retry.text
    assert pay.executions == 1


async def test_settles_without_receipt_when_no_signing_key(
    pay: PayHarness, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key="")
    session = await pay.create()
    settled = (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "nokey")})).json()
    assert settled["status"] == "settled" and settled["receipt"] is None


# ---------------------------------------------------------------- verification result checks (M1, PR #90 shape)


def _result(**overrides: Any) -> FakeVerification:
    values: dict[str, Any] = {
        "verified": True,
        "txid": _tx("r"),
        "paid_sompi": 10_000_000_123,
        "expected_address": MERCHANT_ADDRESS,
        "confirmations_or_accepted": True,
        "reason": "verified",
    }
    values.update(overrides)
    return FakeVerification(**values)


@pytest.mark.parametrize(
    ("overrides", "status", "code"),
    [
        ({"verified": False, "reason": "rpc_unavailable", "paid_sompi": 10_000_000_123}, 503, "rpc_unavailable"),
        ({"verified": False, "reason": "engine_error"}, 503, "rpc_unavailable"),
        ({"verified": False, "reason": "tx_not_found"}, 402, "l1_payment_not_found"),
        ({"verified": False, "reason": "wrong_recipient"}, 402, "l1_payment_not_found"),
        ({"verified": False, "reason": "underpaid"}, 402, "l1_underpaid"),
        ({"verified": False, "reason": "network_mismatch"}, 403, "pay_network_mismatch"),
        ({"verified": False, "reason": "invalid_txid"}, 402, "l1_verification_failed"),
        ({"expected_address": OTHER_ADDRESS}, 402, "l1_payment_not_found"),
        ({"confirmations_or_accepted": False}, 402, "l1_payment_not_found"),
        ({"paid_sompi": 10_000_000_122}, 402, "l1_underpaid"),
        ({"paid_sompi": 10_000_000_124}, 402, "l1_amount_mismatch"),
        ({"txid": _tx("other")}, 402, "l1_txid_mismatch"),
        ({"min_block_daa_score": STUB_DAA - 1}, 402, "l1_tx_predates_session"),
    ],
)
def test_check_verification_fails_closed(overrides: dict[str, Any], status: int, code: str) -> None:
    with pytest.raises(PayApiError) as caught:
        check_verification(_result(**overrides), txid=_tx("r"), session=_session_model())
    assert (caught.value.status_code, caught.value.code) == (status, code)


@dataclass(frozen=True)
class NoVerifiedField:
    paid_sompi: int


@dataclass(frozen=True)
class StringVerified:
    verified: str
    paid_sompi: int


@pytest.mark.parametrize(
    "result", [None, {"verified": True}, NoVerifiedField(10_000_000_123), StringVerified("true", 10_000_000_123)]
)
def test_check_verification_rejects_unknown_shapes(result: object) -> None:
    with pytest.raises(PayApiError) as caught:
        check_verification(result, txid=_tx("r"), session=_session_model())
    assert caught.value.status_code == 402


def test_check_verification_falls_back_to_block_daa_score() -> None:
    old = SimpleNamespace(**{**_result().__dict__, "block_daa_score": 1})
    with pytest.raises(PayApiError) as caught:
        check_verification(old, txid=_tx("r"), session=_session_model())
    assert (caught.value.status_code, caught.value.code) == (402, "l1_tx_predates_session")
    fresh = SimpleNamespace(**{**_result().__dict__, "block_daa_score": STUB_DAA})
    check_verification(fresh, txid=_tx("r"), session=_session_model())


def test_check_verification_accepts_exact_fresh_payment() -> None:
    check_verification(_result(min_block_daa_score=STUB_DAA), txid=_tx("r"), session=_session_model())


@pytest.mark.parametrize(
    ("result_overrides", "session_overrides", "status", "code"),
    [
        ({}, {}, 402, "l1_daa_score_missing"),  # no DAA on the verification result
        ({"min_block_daa_score": STUB_DAA}, {"created_at_daa": None}, 503, "rpc_unavailable"),
        ({}, {"created_at_daa": None}, 503, "rpc_unavailable"),
    ],
)
def test_check_verification_fails_closed_without_freshness_proof(
    result_overrides: dict[str, Any], session_overrides: dict[str, Any], status: int, code: str
) -> None:
    with pytest.raises(PayApiError) as caught:
        check_verification(_result(**result_overrides), txid=_tx("r"), session=_session_model(**session_overrides))
    assert (caught.value.status_code, caught.value.code) == (status, code)


# ---------------------------------------------------------------- confirm: TN10 sandbox simulation


@pytest.mark.parametrize(("asset", "chain", "address", "canonical"), LIVE_STABLE_RAILS)
async def test_sandbox_simulate_on_demo_session_produces_bridge_payout(
    pay: PayHarness, asset: str, chain: str, address: str, canonical: str
) -> None:
    session = await pay.create(
        demo=True, amount_usd="19.99", settlement_asset=asset, settlement_chain=chain, settlement_address=address
    )
    response = await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    assert response.status_code == 200, response.text
    settled = response.json()
    assert settled["settlement_kind"] == "sandbox_simulated"
    assert settled["txid"] is None
    payout = settled["payout"]
    assert payout["router"] == "tn10-sandbox-bridge"
    assert payout["mode"] == "swap_bridge_1to1_usd"
    assert payout["status"] == "simulated_settled"
    assert (payout["payout_asset"], payout["payout_chain"], payout["payout_address"]) == (asset, chain, canonical)
    assert payout["payout_amount_usd"] == "19.99"
    assert payout["payout_tx_ref"].startswith("tn10-sandbox:")
    receipt = settled["receipt"]
    assert receipt["txid"] == sandbox_ref(session["session_id"])
    assert receipt["endpoint_slug"] == "pay-sandbox/acme-shop"
    assert receipt["payment_kind"] == "sandbox"
    assert pay.chain.calls == []


async def test_sandbox_receipt_uses_separate_key_and_tag_and_is_not_served(pay: PayHarness) -> None:
    session = await pay.create(demo=True)
    settled = (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).json()
    receipt = settled["receipt"]
    assert receipt["key_id"] == SANDBOX_PUBKEY_HEX != TEST_RECEIPT_PUBKEY_HEX
    assert receipt["payment_kind"] == "sandbox"
    assert _verify_sandbox_receipt(receipt)
    assert not _verify_sandbox_receipt(receipt, TEST_RECEIPT_PUBKEY_HEX)  # not the production key
    assert not _verify_receipt(receipt, SANDBOX_PUBKEY_HEX)  # not the production tag
    assert not _verify_receipt(receipt)
    assert (await pay.client.get(f"/v1/receipts/{receipt['txid']}")).status_code == 404
    assert await pay.redis.get(receipt_redis_key(receipt["txid"])) is None
    published = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()["receipt"]
    assert published == receipt


async def test_demo_session_paid_on_l1_gets_a_sandbox_receipt_only(pay: PayHarness) -> None:
    session = await pay.create(demo=True)
    txid = pay.pay(session, "demo-l1")
    settled = (await pay.confirm(session["session_id"], {"txid": txid})).json()
    assert settled["settlement_kind"] == "l1"
    assert settled["receipt"]["payment_kind"] == "sandbox"
    assert settled["receipt"]["endpoint_slug"] == "pay-sandbox/acme-shop"
    assert _verify_sandbox_receipt(settled["receipt"])
    assert (await pay.client.get(f"/v1/receipts/{txid}")).status_code == 404


async def test_fallback_rate_demo_session_can_only_simulate(pay: PayHarness) -> None:
    pay.oracle.rate = None
    session = await pay.create(demo=True)
    assert session["kas_usd_rate_source"] == "fallback"
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "fallback-l1")})
    assert (response.status_code, response.json()["error"]) == (422, "demo_fallback_rate_sandbox_only")
    assert pay.chain.calls == []
    assert (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).status_code == 200


async def test_sandbox_simulate_on_direct_kas_demo_is_marked_simulated(pay: PayHarness) -> None:
    session = await pay.create(demo=True)
    payout = (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).json()["payout"]
    assert payout["router"] == "direct-kas-l1"
    assert payout["status"] == "simulated_settled"


async def test_sandbox_simulate_is_forbidden_on_non_demo_session(pay: PayHarness) -> None:
    session = await pay.create()
    response = await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    assert (response.status_code, response.json()["error"]) == (403, "sandbox_simulate_forbidden")
    assert pay.executions == 0


async def test_sandbox_simulate_is_forbidden_on_mainnet(pay: PayHarness) -> None:
    session = await pay.create(demo=True)
    pay.use_network("kaspa:mainnet")
    response = await pay.confirm(session["session_id"], {"sandbox_simulate": True})
    assert (response.status_code, response.json()["error"]) == (403, "sandbox_simulate_forbidden")
    # A TN10 session can never settle on another network (and vice versa).
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "mainnet")})
    assert (response.status_code, response.json()["error"]) == (403, "pay_network_mismatch")
    assert pay.executions == 0
    assert pay.chain.calls == []


# ---------------------------------------------------------------- routers


def _evidence(asset: str, chain: str, network: str = "kaspa:testnet-10", txid: str | None = None) -> SettlementEvidence:
    return SettlementEvidence(
        session_id="pay_" + "0" * 32,
        network=network,
        settlement_asset=asset,
        settlement_chain=chain,
        settlement_address=EVM_ADDRESS if asset != "KAS" else MERCHANT_ADDRESS,
        amount_usd=Decimal("5.00"),
        quoted_sompi=4_000_000_000,
        txid=txid,
        simulated_ref=None if txid else "f" * 64,
    )


async def test_sandbox_bridge_router_refuses_mainnet() -> None:
    with pytest.raises(PayoutNetworkError):
        await SandboxStablecoinBridgeRouter().execute(_evidence("USDC", "base", network="kaspa:mainnet"))


async def test_direct_kas_router_settles_l1_on_mainnet() -> None:
    record = await DirectKasPayoutRouter().execute(_evidence("KAS", "kaspa", network="kaspa:mainnet", txid=_tx("m")))
    assert (record.network, record.status, record.payout_tx_ref) == ("kaspa:mainnet", "settled_l1", _tx("m"))


async def test_direct_kas_router_refuses_a_simulation_on_mainnet() -> None:
    with pytest.raises(PayoutNetworkError) as caught:
        await DirectKasPayoutRouter().execute(_evidence("KAS", "kaspa", network="kaspa:mainnet"))
    assert caught.value.code == "pay_testnet_only"


async def test_direct_kas_router_refuses_unknown_networks() -> None:
    with pytest.raises(PayoutNetworkError) as caught:
        await DirectKasPayoutRouter().execute(_evidence("KAS", "kaspa", network="kaspa:testnet-11", txid=_tx("x")))
    assert caught.value.code == "pay_network_unsupported"


async def test_routers_refuse_rails_they_do_not_own() -> None:
    with pytest.raises(UnsupportedRailError):
        await SandboxStablecoinBridgeRouter().execute(_evidence("KAS", "kaspa"))
    with pytest.raises(UnsupportedRailError):
        await DirectKasPayoutRouter().execute(_evidence("USDC", "base"))


def test_select_router_maps_every_rail() -> None:
    routers = default_routers()
    assert select_router("KAS", "kaspa", routers).name == "direct-kas-l1"
    for asset, chain, _, _ in STABLE_RAILS:
        assert select_router(asset, chain, routers).name == "tn10-sandbox-bridge"
    with pytest.raises(UnsupportedRailError):
        select_router("USDC", "bnb", routers)


async def test_direct_kas_payout_record_is_settled_l1() -> None:
    record = await DirectKasPayoutRouter().execute(_evidence("KAS", "kaspa", txid=_tx("l1")))
    assert record.status == "settled_l1" and record.payout_tx_ref == _tx("l1")
    assert record.payout_amount_sompi == 4_000_000_000


# ---------------------------------------------------------------- app.pay_addresses shim

shim_only = pytest.mark.skipif(PAY_ADDRESSES_SOURCE != "shim", reason="02's app.pay_addresses is live")


@shim_only
@pytest.mark.parametrize(
    ("asset", "chain", "address", "canonical"),
    [("KAS", "kaspa", MERCHANT_ADDRESS, MERCHANT_ADDRESS), *STABLE_RAILS],
)
def test_shim_accepts_valid_targets_and_canonicalises_evm(asset: str, chain: str, address: str, canonical: str) -> None:
    target = shim_validate_settlement_address(asset, chain, address)
    assert target.address == canonical and target.network == "kaspa:testnet-10"


@shim_only
def test_shim_refuses_mainnet_and_bad_checksums() -> None:
    with pytest.raises(ValueError, match="mainnet"):
        shim_validate_settlement_address("KAS", "kaspa", MAINNET_ADDRESS)
    with pytest.raises(ValueError, match="testnet-10"):
        shim_validate_settlement_address("KAS", "kaspa", MERCHANT_ADDRESS, network="kaspa:mainnet")
    with pytest.raises(ValueError, match="EIP-55"):
        shim_validate_settlement_address("USDC", "base", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAeD")


@dataclass
class UtxoEngine:
    entries: list[dict[str, Any]]

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        return self.entries

    async def virtual_daa_score(self) -> int:
        return STUB_DAA


def _utxo(txid: str, index: int, amount: int, daa: int = STUB_DAA + 10) -> dict[str, Any]:
    script = {"version": 0, "script": "20" + "11" * 32 + "ac"}
    return {
        "outpoint": {"transactionId": txid, "index": index},
        "utxoEntry": {"amount": amount, "scriptPublicKey": script, "blockDaaScore": daa},
    }


@shim_only
async def test_shim_verifier_reports_like_pr90() -> None:
    txid = _tx("shim")
    engine = UtxoEngine([_utxo(txid, 0, 60, daa=7), _utxo(txid, 1, 40, daa=9), _utxo(_tx("other"), 0, 999)])
    kwargs: dict[str, Any] = {"expected_address": MERCHANT_ADDRESS, "kaspa_engine": engine}
    result = await shim_verify_pay_l1_settlement(txid, min_amount_sompi=100, **kwargs)
    assert (result.verified, result.paid_sompi, result.reason, result.min_block_daa_score) == (True, 100, "verified", 7)
    assert result.confirmations_or_accepted is True
    short = await shim_verify_pay_l1_settlement(txid, min_amount_sompi=101, **kwargs)
    assert (short.verified, short.reason) == (False, "underpaid")
    missing = await shim_verify_pay_l1_settlement(_tx("absent"), min_amount_sompi=1, **kwargs)
    assert (missing.verified, missing.reason) == (False, "tx_not_found")
    wrong_net = await shim_verify_pay_l1_settlement(
        txid, min_amount_sompi=1, expected_network="kaspa:mainnet", **kwargs
    )
    assert wrong_net.reason == "network_mismatch"


@shim_only
async def test_default_verifier_wiring_uses_the_node_utxo_index(
    app: FastAPI, client: httpx.AsyncClient, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    response = await client.post("/v1/pay/sessions", json=session_body())
    session = response.json()
    txid = _tx("wired")
    app.state.engine = UtxoEngine([_utxo(txid, 0, session["quoted_sompi"], daa=2_000_000)])
    settled = await client.post(f"/v1/pay/sessions/{session['session_id']}/confirm", json={"txid": txid})
    assert settled.status_code == 200, settled.text
    assert settled.json()["payout"]["payout_tx_ref"] == txid


# ---------------------------------------------------------------- H1 round 2: fail-closed freshness


async def test_l1_confirm_without_session_daa_fails_closed_503(pay: PayHarness) -> None:
    session = await pay.create()
    key = session_key(session["session_id"])
    stored = PaySession.model_validate_json(await pay.redis.get(key)).model_copy(update={"created_at_daa": None})
    await pay.redis.set(key, stored.model_dump_json(), ex=900)
    txid = pay.pay(session, "no-session-daa", daa=1)
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (503, "rpc_unavailable")
    assert pay.chain.calls == []
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    assert pay.executions == 0


async def test_demo_simulation_still_works_without_session_daa(pay: PayHarness) -> None:
    pay.engine.virtual_daa_error = RpcUnavailableError("node down")
    session = await pay.create(demo=True)
    assert session["created_at_daa"] is None
    assert (await pay.confirm(session["session_id"], {"sandbox_simulate": True})).status_code == 200


async def test_payment_without_daa_score_fails_closed(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "no-result-daa", daa=None)
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (402, "l1_daa_score_missing")
    assert pay.chain.locked_at_call == [(True, True)]
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    assert pay.executions == 0
    pay.chain.accepted[txid] = (session["deposit_address"], session["quoted_sompi"], STUB_DAA)
    assert (await pay.confirm(session["session_id"], {"txid": txid})).status_code == 200


@pytest.mark.parametrize("old_daa", [1, 0, STUB_DAA - 1])
async def test_old_utxo_cannot_settle_new_session(pay: PayHarness, old_daa: int) -> None:
    session = await pay.create()
    txid = pay.pay(session, f"old-{old_daa}", daa=old_daa)
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (402, "l1_tx_predates_session")
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    assert pay.executions == 0


# ---------------------------------------------------------------- H1 round 2: unique active quotes


def _nonce_sequence(monkeypatch: pytest.MonkeyPatch, values: list[int]) -> None:
    pending = list(values)
    monkeypatch.setattr(pay_checkout, "payment_nonce_sompi", lambda: pending.pop(0) if pending else 424_242)


async def test_quote_reservation_is_held_for_the_session_lifetime(pay: PayHarness) -> None:
    session = await pay.create()
    key = active_quote_key(session["deposit_address"], session["quoted_sompi"])
    assert await pay.redis.get(key) == session["session_id"]
    assert 900 < await pay.redis.ttl(key) <= 900 + 3600


async def test_rng_collision_is_retried_with_a_fresh_nonce(pay: PayHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    _nonce_sequence(monkeypatch, [7_777])
    first = await pay.create()
    assert first["quoted_sompi"] == 10_000_000_000 + 7_777
    # The RNG returns the same nonce again; SET NX rejects it and the next fresh nonce is used.
    _nonce_sequence(monkeypatch, [7_777, 7_777, 8_888])
    second = await pay.create()
    assert second["quoted_sompi"] == 10_000_000_000 + 8_888
    assert second["deposit_address"] == first["deposit_address"]


async def test_same_amount_on_another_deposit_address_may_share_a_nonce(
    pay: PayHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pay_checkout, "payment_nonce_sompi", lambda: 7_777)
    first = await pay.create()
    other = await pay.create(settlement_address=OTHER_ADDRESS)
    assert other["quoted_sompi"] == first["quoted_sompi"]


async def test_concurrent_sessions_never_share_a_quoted_amount(
    pay: PayHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Odd draws all collide on nonce 5; even draws (the retries) get a fresh nonce each.
    state = {"calls": 0, "fresh": 1_000}

    def nonce() -> int:
        state["calls"] += 1
        if state["calls"] % 2 == 1:
            return 5
        state["fresh"] += 1
        return state["fresh"]

    monkeypatch.setattr(pay_checkout, "payment_nonce_sompi", nonce)
    responses = await asyncio.gather(*(pay.client.post("/v1/pay/sessions", json=session_body()) for _ in range(12)))
    assert all(r.status_code == 201 for r in responses), [r.text for r in responses]
    quotes = [r.json()["quoted_sompi"] for r in responses]
    assert len(set(quotes)) == len(quotes)


async def test_quote_reservation_exhaustion_is_503(pay: PayHarness, monkeypatch: pytest.MonkeyPatch) -> None:
    _nonce_sequence(monkeypatch, [31_337])
    first = await pay.create()
    monkeypatch.setattr(pay_checkout, "payment_nonce_sompi", lambda: 31_337)
    response = await pay.client.post("/v1/pay/sessions", json=session_body())
    assert (response.status_code, response.json()["error"]) == (503, "quote_unavailable")
    assert await pay.redis.get(active_quote_key(first["deposit_address"], first["quoted_sompi"])) == first["session_id"]


@pytest.mark.parametrize(
    ("asset", "chain"),
    [("usdt", "TRC20"), (" USDT ", "trc20"), ("USDT", " trc20 "), ("tron", "usdt"), ("TRON", " USDT")],
)
async def test_retired_tron_rail_variants_are_refused_with_unsupported_rail(
    pay: PayHarness, asset: str, chain: str
) -> None:
    # Case and whitespace variants, and the swap-side name tron:usdt, get the same 422 unsupported_rail.
    response = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(settlement_asset=asset, settlement_chain=chain, settlement_address=TRON_ADDRESS),
    )
    assert (response.status_code, response.json()["error"]) == (422, "unsupported_rail")
