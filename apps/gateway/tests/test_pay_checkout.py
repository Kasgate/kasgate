"""KasGate Pay checkout API (KCOS-19, testnet-10): sessions, strict quotes, confirm locking and red-team cases."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app import pay_checkout
from app.bip340 import verify_schnorr
from app.pay_checkout import (
    PAY_ADDRESSES_SOURCE,
    get_l1_verifier,
    get_pay_network,
    get_payout_routers,
    parse_amount_usd,
    quote_sompi,
    sandbox_ref,
    session_key,
    session_lock_key,
    shim_validate_settlement_address,
    shim_verify_pay_l1_settlement,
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
from app.payments import PaymentVerificationError, RpcUnavailableError
from app.proxy import lock_key as shared_tx_lock_key
from app.receipts import receipt_digest, receipt_redis_key
from tests.conftest import MERCHANT_ADDRESS, MERCHANT_KEY, OTHER_ADDRESS, TREASURY, SettingsOverride, StubOracle
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX

EVM_ADDRESS = "0x" + "ab" * 20
SOLANA_ADDRESS = "So11111111111111111111111111111111111111112"
TRON_ADDRESS = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
MAINNET_ADDRESS = MERCHANT_KEY.to_address("mainnet").to_string()

STABLE_RAILS: list[tuple[str, str, str]] = [
    ("USDC", "base", EVM_ADDRESS),
    ("USDC", "solana", SOLANA_ADDRESS),
    ("USDT", "bnb", EVM_ADDRESS),
    ("USDT", "trc20", TRON_ADDRESS),
    ("USDT", "base", EVM_ADDRESS),
    ("USDT", "solana", SOLANA_ADDRESS),
]


def _tx(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


# ---------------------------------------------------------------- doubles


@dataclass
class FakeChain:
    """Stands in for app.pay_addresses.verify_pay_l1_settlement: accepted txid -> (address, amount)."""

    accepted: dict[str, tuple[str, int]] = field(default_factory=dict)
    error: Exception | None = None
    delay: float = 0.0
    calls: list[str] = field(default_factory=list)
    locked_at_call: list[tuple[bool, bool]] = field(default_factory=list)
    redis: Any = None

    async def __call__(
        self,
        txid: str,
        *,
        expected_address: str,
        min_amount_sompi: int,
        kaspa_engine: Any,
        expected_network: str = "kaspa:testnet-10",
    ) -> dict[str, Any]:
        self.calls.append(txid)
        if self.redis is not None:
            self.locked_at_call.append(
                (
                    await self.redis.get(txid_lock_key(txid)) is not None,
                    await self.redis.get(shared_tx_lock_key(txid)) is not None,
                )
            )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        assert expected_network == "kaspa:testnet-10"
        seen = self.accepted.get(txid)
        if seen is None:
            raise PaymentVerificationError("l1_payment_not_found", "not accepted on L1")
        address, amount = seen
        if address != expected_address:
            raise PaymentVerificationError("l1_wrong_address", "pays another address")
        if amount < min_amount_sompi:
            raise PaymentVerificationError("l1_underpaid", "underpaid")
        return {"txid": txid, "amount_sompi": amount}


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

    @property
    def executions(self) -> int:
        return sum(len(r.executions) for r in self.routers)

    def use_network(self, network: str) -> None:
        self.app.dependency_overrides[get_pay_network] = lambda: network

    async def create(self, **overrides: Any) -> dict[str, Any]:
        response = await self.client.post("/v1/pay/sessions", json=session_body(**overrides))
        assert response.status_code == 201, response.text
        data: dict[str, Any] = response.json()
        return data

    async def confirm(self, session_id: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(f"/v1/pay/sessions/{session_id}/confirm", json=body)

    def pay(self, session: dict[str, Any], label: str, amount: int | None = None) -> str:
        txid = _tx(label)
        self.chain.accepted[txid] = (session["deposit_address"], session["quoted_sompi"] if amount is None else amount)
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
    app: FastAPI, client: httpx.AsyncClient, redis: Any, stub_oracle: StubOracle, override_settings: SettingsOverride
) -> AsyncIterator[PayHarness]:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    chain = FakeChain(redis=redis)
    direct, bridge = DirectKasPayoutRouter(), SandboxStablecoinBridgeRouter()
    routers = (CountingRouter(direct), CountingRouter(bridge))
    app.dependency_overrides[get_l1_verifier] = lambda: chain
    app.dependency_overrides[get_payout_routers] = lambda: routers
    yield PayHarness(app=app, client=client, redis=redis, chain=chain, routers=routers, oracle=stub_oracle)
    for dep in (get_l1_verifier, get_payout_routers, get_pay_network):
        app.dependency_overrides.pop(dep, None)


def _verify_receipt(receipt: dict[str, Any]) -> bool:
    fields = {k: v for k, v in receipt.items() if k != "gateway_signature"}
    return receipt["scheme"] == "kasgate-receipt-v1" and verify_schnorr(
        receipt_digest(fields), bytes.fromhex(TEST_RECEIPT_PUBKEY_HEX), bytes.fromhex(receipt["gateway_signature"])
    )


# ---------------------------------------------------------------- config


async def test_config_reports_tn10_rails(pay: PayHarness) -> None:
    response = await pay.client.get("/v1/pay/config")
    assert response.status_code == 200
    data = response.json()
    assert data["network"] == "kaspa:testnet-10"
    assert data["sandbox_enabled"] is True
    assert data["script_url"] == "https://kasgate.dagvault.io/pay/v1/auto.js"
    assert data["kas_usd_rate"] == "0.12500000"
    assert data["kas_usd_rate_source"] == "oracle"
    assert data["supported_rails"] == [
        "kas:kaspa",
        "usdc:base",
        "usdc:solana",
        "usdt:bnb",
        "usdt:trc20",
        "usdt:base",
        "usdt:solana",
    ]


async def test_config_falls_back_when_oracle_down(pay: PayHarness) -> None:
    pay.oracle.rate = None
    data = (await pay.client.get("/v1/pay/config")).json()
    assert data["kas_usd_rate_source"] == "fallback"
    assert Decimal(data["kas_usd_rate"]) > 0


async def test_every_pay_endpoint_refuses_mainnet(pay: PayHarness) -> None:
    pay.use_network("kaspa:mainnet")
    assert (await pay.client.get("/v1/pay/config")).json()["error"] == "pay_testnet_only"
    response = await pay.client.post("/v1/pay/sessions", json=session_body())
    assert (response.status_code, response.json()["error"]) == (403, "pay_testnet_only")
    response = await pay.client.get("/v1/pay/sessions/pay_" + "0" * 32)
    assert response.status_code == 403


# ---------------------------------------------------------------- sessions


async def test_create_direct_kas_session_is_non_custodial(pay: PayHarness) -> None:
    session = await pay.create()
    assert session["session_id"].startswith("pay_") and len(session["session_id"]) == 36
    assert session["status"] == "pending"
    assert session["network"] == "kaspa:testnet-10"
    assert session["deposit_address"] == MERCHANT_ADDRESS == session["settlement_address"]
    assert session["amount_usd"] == "12.50"
    assert session["quoted_sompi"] == 10_000_000_000  # $12.50 / $0.125 = 100 KAS
    assert session["rail"] == "kas:kaspa"
    assert session["payout"] is None and session["receipt"] is None
    created = datetime.fromisoformat(session["created_at"])
    assert datetime.fromisoformat(session["expires_at"]) - created == timedelta(seconds=900)
    ttl = await pay.redis.ttl(session_key(session["session_id"]))
    assert 900 < ttl <= 900 + 3600


@pytest.mark.parametrize(("asset", "chain", "address"), STABLE_RAILS)
async def test_create_stablecoin_sessions_deposit_to_tn10_treasury(
    pay: PayHarness, asset: str, chain: str, address: str
) -> None:
    session = await pay.create(
        settlement_asset=asset.lower(), settlement_chain=chain.upper(), settlement_address=address
    )
    assert session["settlement_asset"] == asset and session["settlement_chain"] == chain
    assert session["deposit_address"] == TREASURY
    assert session["deposit_address"].startswith("kaspatest:")
    assert session["rail"] == f"{asset.lower()}:{chain}"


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
    assert session["quoted_sompi"] == 8_000_000_000_000
    pay.oracle.rate = Decimal("0.04")
    assert (await pay.create(amount_usd="0.01"))["quoted_sompi"] == 25_000_000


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
    ],
)
async def test_create_rejects_extra_fields_without_echo(pay: PayHarness, extra: dict[str, Any]) -> None:
    response = await pay.client.post("/v1/pay/sessions", json={**session_body(), **extra})
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid_request"
    for value in extra.values():
        assert str(value) not in response.text or str(value) == "1"
    assert set(body) == {"error", "message"}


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


async def test_create_rejects_non_object_and_oversized_bodies(pay: PayHarness) -> None:
    assert (await pay.client.post("/v1/pay/sessions", json=[session_body()])).status_code == 422
    assert (await pay.client.post("/v1/pay/sessions", content=b"{not json")).status_code == 422
    big = session_body(item_name="x" * 20_000)
    assert (await pay.client.post("/v1/pay/sessions", json=big)).status_code == 413


async def test_oracle_down_refuses_real_sessions_but_demo_uses_fallback(pay: PayHarness) -> None:
    pay.oracle.rate = None
    response = await pay.client.post("/v1/pay/sessions", json=session_body())
    assert (response.status_code, response.json()["error"]) == (503, "oracle_unavailable")
    session = await pay.create(demo=True)
    assert session["kas_usd_rate_source"] == "fallback"
    assert session["quoted_sompi"] == 12_500_000_000  # $12.50 / $0.10


async def test_quote_is_immutable_server_side(pay: PayHarness) -> None:
    session = await pay.create()
    pay.oracle.rate = Decimal("10")
    again = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert again["quoted_sompi"] == session["quoted_sompi"] == 10_000_000_000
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
    assert receipt["endpoint_slug"] == "pay/acme-shop"
    assert receipt["response_status"] == 200
    assert receipt["settled_at"] == settled["settled_at"]
    assert _verify_receipt(receipt)
    assert pay.chain.locked_at_call == [(True, True)]  # txid locked BEFORE verification
    lookup = await pay.client.get(f"/v1/receipts/{txid}")
    assert lookup.status_code == 200
    assert lookup.json() == receipt
    assert _verify_receipt(lookup.json())
    assert await pay.redis.ttl(txid_lock_key(txid)) == -1
    assert await pay.redis.ttl(shared_tx_lock_key(txid)) == -1
    assert 0 < await pay.redis.ttl(session_key(session["session_id"])) <= 86_400
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    fetched = (await pay.client.get(f"/v1/pay/sessions/{session['session_id']}")).json()
    assert fetched == settled


async def test_tampered_receipt_does_not_verify(pay: PayHarness) -> None:
    session = await pay.create()
    settled = (await pay.confirm(session["session_id"], {"txid": pay.pay(session, "tamper-receipt")})).json()
    forged = {**settled["receipt"], "endpoint_slug": "pay/evil"}
    assert not _verify_receipt(forged)


async def test_replayed_txid_cannot_settle_a_second_session(pay: PayHarness) -> None:
    first = await pay.create()
    second = await pay.create()
    txid = pay.pay(first, "replay")
    assert (await pay.confirm(first["session_id"], {"txid": txid})).status_code == 200
    pay.chain.accepted[txid] = (second["deposit_address"], second["quoted_sompi"])
    response = await pay.confirm(second["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (409, "txid_already_used")
    assert pay.chain.calls == [txid]
    still = (await pay.client.get(f"/v1/pay/sessions/{second['session_id']}")).json()
    assert still["status"] == "pending"
    assert pay.executions == 1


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


@pytest.mark.parametrize(
    ("setup", "status", "code"),
    [
        ("underpaid", 402, "l1_underpaid"),
        ("wrong_address", 402, "l1_wrong_address"),
        ("unconfirmed", 402, "l1_payment_not_found"),
        ("rpc_down", 503, "rpc_unavailable"),
        ("crash", 503, "l1_unavailable"),
    ],
)
async def test_failed_verification_releases_locks_and_retry_succeeds(
    pay: PayHarness, setup: str, status: int, code: str
) -> None:
    session = await pay.create()
    txid = _tx(f"retry-{setup}")
    if setup == "underpaid":
        pay.chain.accepted[txid] = (session["deposit_address"], session["quoted_sompi"] - 1)
    elif setup == "wrong_address":
        pay.chain.accepted[txid] = (OTHER_ADDRESS, session["quoted_sompi"])
    elif setup == "rpc_down":
        pay.chain.error = RpcUnavailableError("node down")
    elif setup == "crash":
        pay.chain.error = RuntimeError("boom")
    response = await pay.confirm(session["session_id"], {"txid": txid})
    assert (response.status_code, response.json()["error"]) == (status, code)
    assert pay.chain.locked_at_call == [(True, True)]
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(session_lock_key(session["session_id"])) is None
    assert pay.executions == 0
    pay.chain.error = None
    pay.chain.accepted[txid] = (session["deposit_address"], session["quoted_sompi"])
    retry = await pay.confirm(session["session_id"], {"txid": txid})
    assert retry.status_code == 200, retry.text
    assert pay.executions == 1


async def test_overpayment_is_accepted(pay: PayHarness) -> None:
    session = await pay.create()
    txid = pay.pay(session, "overpay", amount=session["quoted_sompi"] + 5)
    assert (await pay.confirm(session["session_id"], {"txid": txid})).status_code == 200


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


async def test_concurrent_sandbox_confirms_settle_once(pay: PayHarness) -> None:
    session = await pay.create(
        demo=True, settlement_asset="USDT", settlement_chain="trc20", settlement_address=TRON_ADDRESS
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


# ---------------------------------------------------------------- confirm: TN10 sandbox simulation


@pytest.mark.parametrize(("asset", "chain", "address"), STABLE_RAILS)
async def test_sandbox_simulate_on_demo_session_produces_bridge_payout(
    pay: PayHarness, asset: str, chain: str, address: str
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
    assert (payout["payout_asset"], payout["payout_chain"], payout["payout_address"]) == (asset, chain, address)
    assert payout["payout_amount_usd"] == "19.99"
    assert payout["payout_tx_ref"].startswith("tn10-sandbox:")
    receipt = settled["receipt"]
    assert receipt["txid"] == sandbox_ref(session["session_id"])
    assert receipt["endpoint_slug"] == "pay-sandbox/acme-shop"
    assert _verify_receipt(receipt)
    lookup = await pay.client.get(f"/v1/receipts/{receipt['txid']}")
    assert lookup.status_code == 200 and lookup.json() == receipt
    assert pay.chain.calls == []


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
    response = await pay.confirm(session["session_id"], {"txid": pay.pay(session, "mainnet")})
    assert (response.status_code, response.json()["error"]) == (403, "pay_testnet_only")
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


async def test_direct_kas_router_refuses_mainnet() -> None:
    with pytest.raises(PayoutNetworkError):
        await DirectKasPayoutRouter().execute(_evidence("KAS", "kaspa", network="kaspa:mainnet", txid=_tx("m")))


async def test_routers_refuse_rails_they_do_not_own() -> None:
    with pytest.raises(UnsupportedRailError):
        await SandboxStablecoinBridgeRouter().execute(_evidence("KAS", "kaspa"))
    with pytest.raises(UnsupportedRailError):
        await DirectKasPayoutRouter().execute(_evidence("USDC", "base"))


def test_select_router_maps_every_rail() -> None:
    routers = default_routers()
    assert select_router("KAS", "kaspa", routers).name == "direct-kas-l1"
    for asset, chain, _ in STABLE_RAILS:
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
@pytest.mark.parametrize(("asset", "chain", "address"), [("KAS", "kaspa", MERCHANT_ADDRESS), *STABLE_RAILS])
def test_shim_accepts_valid_targets(asset: str, chain: str, address: str) -> None:
    target = shim_validate_settlement_address(asset, chain, address)
    assert target.address == address and target.network == "kaspa:testnet-10"


@shim_only
def test_shim_refuses_mainnet() -> None:
    with pytest.raises(Exception, match="mainnet_address_refused"):
        shim_validate_settlement_address("KAS", "kaspa", MAINNET_ADDRESS)
    with pytest.raises(Exception, match="pay_testnet_only"):
        shim_validate_settlement_address("KAS", "kaspa", MERCHANT_ADDRESS, network="kaspa:mainnet")


@dataclass
class UtxoEngine:
    entries: list[dict[str, Any]]

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        return self.entries


def _utxo(txid: str, index: int, amount: int) -> dict[str, Any]:
    return {
        "outpoint": {"transactionId": txid, "index": index},
        "utxoEntry": {
            "amount": amount,
            "scriptPublicKey": {"version": 0, "script": "20" + "11" * 32 + "ac"},
            "blockDaaScore": 7,
        },
    }


@shim_only
async def test_shim_verifier_sums_outputs_and_rejects_missing_or_short() -> None:
    txid = _tx("shim")
    engine = UtxoEngine([_utxo(txid, 0, 60), _utxo(txid, 1, 40), _utxo(_tx("other"), 0, 999)])
    result = await shim_verify_pay_l1_settlement(
        txid, expected_address=MERCHANT_ADDRESS, min_amount_sompi=100, kaspa_engine=engine
    )
    assert result.amount_sompi == 100
    with pytest.raises(Exception, match="l1_underpaid"):
        await shim_verify_pay_l1_settlement(
            txid, expected_address=MERCHANT_ADDRESS, min_amount_sompi=101, kaspa_engine=engine
        )
    with pytest.raises(Exception, match="l1_payment_not_found"):
        await shim_verify_pay_l1_settlement(
            _tx("absent"), expected_address=MERCHANT_ADDRESS, min_amount_sompi=1, kaspa_engine=engine
        )
    with pytest.raises(Exception, match="pay_testnet_only"):
        await shim_verify_pay_l1_settlement(
            txid,
            expected_address=MERCHANT_ADDRESS,
            min_amount_sompi=1,
            kaspa_engine=engine,
            expected_network="kaspa:mainnet",
        )


@shim_only
async def test_default_verifier_wiring_uses_the_node_utxo_index(
    app: FastAPI, client: httpx.AsyncClient, override_settings: SettingsOverride
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    response = await client.post("/v1/pay/sessions", json=session_body())
    session = response.json()
    txid = _tx("wired")
    app.state.engine = UtxoEngine([_utxo(txid, 0, session["quoted_sompi"])])
    settled = await client.post(f"/v1/pay/sessions/{session['session_id']}/confirm", json={"txid": txid})
    assert settled.status_code == 200, settled.text
    assert settled.json()["payout"]["payout_tx_ref"] == txid
