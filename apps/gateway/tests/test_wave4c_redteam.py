"""Wave 4C PR-4C-3: offline red-team suite for the non-custodial stablecoin rail (Kaspa L1 -> USDC / USDT).

Every attack runs against ``MockSwapProvider``, ``MockDestinationVerifier`` and in-memory Kaspa lookups; nothing here
touches a network, a node or a live swap endpoint.

1. Output 1 / Output 2 tampering of the buyer's atomic Kaspa transaction (underpay by 1 sompi, fee omission, swapped
   outputs, treasury-as-deposit, treasury-as-refund, deposit == refund).
2. Spoofed provider status replies (payout / deposit address, payout / deposit amount, swap hash, rail) and payout
   hash reuse (case variants) through the DB UNIQUE guard and ``MockDestinationVerifier``.
3. Beta caps ($250 single checkout, $2,500 per merchant per day, $10,000 global per day): exact boundaries and
   concurrent races that prove a cap can never be exceeded.
4. Cross-network (``kaspa:`` vs ``kaspatest:``) and cross-rail replay, one buyer txid replayed concurrently across two
   settlements, and direct-KAS vs stablecoin double-settlement races at bind time and at sync time.
"""

import asyncio
import hashlib
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from kaspa import Address, PrivateKey, pay_to_address_script
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models import PayOrder, StablecoinSettlement, WebhookEvent
from app.payments import PaymentVerificationError
from app.settlement_verifier import (
    BASE_USDC_CONTRACT,
    FORBIDDEN_RAILS,
    KaspaL1SettlementVerifier,
    KaspaTxOutput,
    KaspaTxRecord,
    L1SettlementProof,
    MockDestinationVerifier,
    usdc_decimal_to_atomic,
)
from app.swap.addresses import validate_refund_address
from app.swap.mock_provider import MockSwapProvider, mock_deposit_address
from app.swap.oracle import GatewayRateOracleFeed
from app.swap.router import StablecoinSettlementRouter
from app.swap.types import (
    InvalidRefundAddressError,
    StablecoinRail,
    SwapOrderResult,
    SwapOrderStatus,
    SwapProviderUnavailableError,
    SwapQuoteError,
)
from app.swap.verifier import NodeBuyerTxVerifier
from tests.conftest import PAYER_ADDRESS, TREASURY, SettingsOverride, bearer, seed_endpoint

USDC_PAYOUT = "0x" + "c4" * 20
TRON_PAYOUT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
REFUND = PAYER_ADDRESS
RATE = Decimal("0.125")
RECEIPT_KEY = "0c" * 32
PAY_EVENTS = ["pay.kas_confirmed", "pay.stablecoin_settled"]
SETTLEMENTS = "/v1/pay/stablecoin/settlements"

DEPOSIT = mock_deposit_address()
# The same keys on the other network: a "kaspa:" twin of a "kaspatest:" address is a different address.
DEPOSIT_MAINNET = PrivateKey("0d" * 32).to_address("mainnet").to_string()
REFUND_MAINNET = PrivateKey("4c" * 32).to_address("mainnet").to_string()
TREASURY_MAINNET = PrivateKey("4d" * 32).to_address("mainnet").to_string()
OTHER_MAINNET = PrivateKey("4e" * 32).to_address("mainnet").to_string()

# Standalone L1 verifier fixtures (20 KAS swap input -> 1.5 % = 0.3 KAS fee).
L1_DEPOSIT = PrivateKey("4f" * 32).to_address("testnet").to_string()
L1_TREASURY = PrivateKey("50" * 32).to_address("testnet").to_string()
L1_CHANGE = PrivateKey("51" * 32).to_address("testnet").to_string()
L1_TXID = "d4" * 32
L1_BLOCK = "e5" * 32
L1_DAA = 2_000_000
SWAP = 2_000_000_000
FEE = 30_000_000


def _now() -> datetime:
    return datetime.now(UTC)


def _hex(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def test_fixture_addresses_are_what_the_suite_assumes() -> None:
    assert PrivateKey("0d" * 32).to_address("testnet").to_string() == DEPOSIT
    assert DEPOSIT.startswith("kaspatest:") and DEPOSIT_MAINNET.startswith("kaspa:")
    assert DEPOSIT.split(":", 1)[1] != DEPOSIT_MAINNET.split(":", 1)[1]  # the checksum binds the prefix
    assert TREASURY.startswith("kaspatest:") and TREASURY != DEPOSIT and REFUND not in (TREASURY, DEPOSIT)


# ============================================================================== shared helpers


class FakeUtxos:
    """The node's UTXO index: address -> [(txid, amount)]; addresses are matched exactly (prefix included)."""

    def __init__(self, by_address: dict[str, list[tuple[str, int]]]) -> None:
        self.by_address = by_address
        self.queried: list[str] = []

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        self.queried.append(address)
        return [
            {"outpoint": {"transactionId": tx, "index": i}, "utxoEntry": {"amount": amount}}
            for i, (tx, amount) in enumerate(self.by_address.get(address, []))
        ]


class SlowVerifier:
    """Accepts any buyer transaction after an optional delay; counts calls (it widens race windows)."""

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls: list[str] = []

    async def verify(self, **kwargs: Any) -> None:
        self.calls.append(kwargs["tx_id"])
        if self.delay:
            await asyncio.sleep(self.delay)


class TamperedMock(MockSwapProvider):
    """A provider whose STATUS replies (post verification) are altered by an attacker in the middle."""

    tamper: dict[str, Any]

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        result = await super().get_order_status(swap_order_id=swap_order_id)
        return result.model_copy(update=self.tamper)


class PeekSpoofMock(MockSwapProvider):
    """A provider whose PRE-verification peek claims the deposit is confirmed, with one field altered."""

    tamper: dict[str, Any]

    async def peek_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        result = await super().peek_order_status(swap_order_id=swap_order_id)
        return result.model_copy(update=self.tamper)


class PayoutHashMock(MockSwapProvider):
    """A provider that reports a chosen merchant payout hash per swap order (to replay one payout)."""

    payout_hashes: dict[str, str]

    async def get_order_status(self, *, swap_order_id: str) -> SwapOrderResult:
        result = await super().get_order_status(swap_order_id=swap_order_id)
        forced = self.payout_hashes.get(swap_order_id)
        if forced is None or result.merchant_stablecoin_tx_hash is None:
            return result
        return result.model_copy(update={"merchant_stablecoin_tx_hash": forced})


async def _rate() -> Decimal:
    return RATE


def _install(app: FastAPI, provider: MockSwapProvider | None = None, **kw: Any) -> MockSwapProvider:
    mock = provider or MockSwapProvider(network="kaspa:testnet-10", rate=_rate, **kw)
    app.state.swap_router = StablecoinSettlementRouter(
        settings=get_settings(), providers=[mock], oracle=GatewayRateOracleFeed(_rate)
    )
    return mock


def _router_with(provider: MockSwapProvider) -> StablecoinSettlementRouter:
    return StablecoinSettlementRouter(
        settings=get_settings(), providers=[provider], oracle=GatewayRateOracleFeed(_rate)
    )


_seq = iter(range(1, 100_000))


async def _merchant(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession]
) -> tuple[uuid.UUID, dict[str, str]]:
    n = next(_seq)
    address = PrivateKey(_hex(f"kasgate-wave4c-redteam-{n}")).to_address("testnet").to_string()
    seed = await seed_endpoint(maker, slug=f"rt4c-{n}", address=address)
    auth = bearer(seed.api_key)
    hook = await client.post(
        "/v1/webhooks", json={"url": "https://hooks.example.com/pay", "event_types": PAY_EVENTS}, headers=auth
    )
    assert hook.status_code == 201, hook.text
    return seed.merchant_id, auth


async def _order(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, amount: str = "10.00") -> str:
    session_id = "pay_" + uuid.uuid4().hex
    now = _now()
    async with maker() as db:
        db.add(
            PayOrder(
                id=uuid.uuid4(),
                session_id=session_id,
                merchant_id=merchant_id,
                status="pending",
                reconciliation_status="pending",
                demo=False,
                merchant_authenticated=True,
                settlement_asset="USDC",
                settlement_chain="base",
                rail="usdc:base",
                settlement_address=USDC_PAYOUT,
                deposit_address=USDC_PAYOUT,
                amount_usd=Decimal(amount),
                gross_sompi=10_000_000_000,
                kas_usd_rate=RATE,
                platform_fee_sompi=150_000_000,
                platform_fee_usd=Decimal("0.19"),
                net_settlement_sompi=9_850_000_000,
                net_settlement_usd=Decimal(amount) - Decimal("0.19"),
                receipt_id="rcpt_" + uuid.uuid4().hex,
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
            )
        )
        await db.commit()
    return session_id


def _body(session_id: str, **overrides: str) -> dict[str, str]:
    body = {
        "session_id": session_id,
        "settlement_rail": "base:usdc",
        "merchant_payout_address": USDC_PAYOUT,
        "buyer_refund_address": REFUND,
    }
    body.update(overrides)
    return body


async def _create(
    client: httpx.AsyncClient,
    maker: async_sessionmaker[AsyncSession],
    merchant_id: uuid.UUID,
    auth: dict[str, str],
    amount: str = "10.00",
    **overrides: str,
) -> httpx.Response:
    return await client.post(
        SETTLEMENTS, json=_body(await _order(maker, merchant_id, amount), **overrides), headers=auth
    )


async def _settlement(
    client: httpx.AsyncClient, maker: async_sessionmaker[AsyncSession], **overrides: str
) -> tuple[uuid.UUID, dict[str, str], dict[str, Any]]:
    merchant_id, auth = await _merchant(client, maker)
    created = await _create(client, maker, merchant_id, auth, **overrides)
    assert created.status_code == 201, created.text
    return merchant_id, auth, created.json()


async def _pay(client: httpx.AsyncClient, auth: dict[str, str], settlement_id: str, txid: str) -> httpx.Response:
    return await client.post(f"{SETTLEMENTS}/{settlement_id}/payment", json={"buyer_kas_txid": txid}, headers=auth)


async def _sync(client: httpx.AsyncClient, auth: dict[str, str], settlement_id: str) -> httpx.Response:
    return await client.post(f"{SETTLEMENTS}/{settlement_id}/sync", headers=auth)


async def _row(maker: async_sessionmaker[AsyncSession], settlement_id: str) -> StablecoinSettlement:
    async with maker() as db:
        return (
            await db.execute(select(StablecoinSettlement).where(StablecoinSettlement.id == uuid.UUID(settlement_id)))
        ).scalar_one()


async def _pay_order(maker: async_sessionmaker[AsyncSession], session_id: str) -> PayOrder:
    async with maker() as db:
        return (await db.execute(select(PayOrder).where(PayOrder.session_id == session_id))).scalar_one()


async def _events_of(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> list[str]:
    async with maker() as db:
        rows = (await db.execute(select(WebhookEvent).where(WebhookEvent.merchant_id == merchant_id))).scalars().all()
    return [event.event_type for event in rows]


def _lock_keys(txid: str) -> list[str]:
    from app.pay_routes import _lock_keys as lock_keys

    return lock_keys(get_settings(), txid)


async def _locks_held(redis: Any, txid: str) -> list[bool]:
    return [bool(await redis.exists(key)) for key in _lock_keys(txid)]


async def _wipe(maker: async_sessionmaker[AsyncSession]) -> None:
    async with maker() as db:
        await db.execute(StablecoinSettlement.__table__.delete())
        await db.commit()


@pytest.fixture
async def swap_db(sessionmaker: async_sessionmaker[AsyncSession]) -> Any:
    """The DB is session-wide: start every API attack from zero swap volume and leave none behind (caps)."""
    await _wipe(sessionmaker)
    yield sessionmaker
    await _wipe(sessionmaker)


@pytest.fixture
def signed(override_settings: SettingsOverride) -> None:
    override_settings(receipt_signing_key=RECEIPT_KEY)


# ============================================================================== 1. Output 1 / Output 2 tampering


def _spk(address: str) -> str:
    return str(pay_to_address_script(Address(address)).script).lower()


def _record(outputs: Sequence[tuple[str, int]]) -> KaspaTxRecord:
    outs = tuple(
        KaspaTxOutput(index=i, amount_sompi=amount, address=address, script_public_key=_spk(address))
        for i, (address, amount) in enumerate(outputs)
    )
    return KaspaTxRecord(txid=L1_TXID, outputs=outs, is_accepted=True, accepting_block_hash=L1_BLOCK, daa_score=L1_DAA)


class FakeLookup:
    def __init__(self, record: KaspaTxRecord | None, *, network_id: str = "kaspa:testnet-10") -> None:
        self.record = record
        self._network_id = network_id
        self.calls = 0

    @property
    def network_id(self) -> str:
        return self._network_id

    async def get_transaction(self, txid: str, *, addresses: Sequence[str]) -> KaspaTxRecord | None:
        self.calls += 1
        return self.record

    async def virtual_daa_score(self) -> int:
        return L1_DAA + 1_000


async def _l1(
    outputs: Sequence[tuple[str, int]],
    *,
    deposit: str = L1_DEPOSIT,
    treasury: str = L1_TREASURY,
    fee: int | None = FEE,
    network: str = "kaspa:testnet-10",
    lookup_network: str = "kaspa:testnet-10",
) -> L1SettlementProof:
    lookup = FakeLookup(_record(outputs), network_id=lookup_network)
    return await KaspaL1SettlementVerifier(lookup, network=network).verify(
        buyer_kas_txid=L1_TXID,
        swap_deposit_address=deposit,
        treasury_address=treasury,
        expected_swap_input_sompi=SWAP,
        expected_protocol_fee_sompi=fee,
    )


async def test_l1_exact_two_outputs_with_change_verify() -> None:
    proof = await _l1([(L1_DEPOSIT, SWAP), (L1_TREASURY, FEE), (L1_CHANGE, 7_000_000_000)])
    assert proof.verified and proof.failure_reason is None
    assert (proof.swap_output_sompi, proof.fee_output_sompi) == (SWAP, FEE)


@pytest.mark.parametrize(
    ("outputs", "reason"),
    [
        pytest.param([(L1_DEPOSIT, SWAP - 1), (L1_TREASURY, FEE)], "underpaid_swap_output", id="output1-minus-1-sompi"),
        pytest.param([(L1_DEPOSIT, SWAP), (L1_TREASURY, FEE - 1)], "underpaid_fee_output", id="output2-minus-1-sompi"),
        pytest.param([(L1_DEPOSIT, SWAP + FEE)], "missing_fee_output", id="fee-omitted-folded-into-deposit"),
        pytest.param([(L1_DEPOSIT, SWAP), (L1_CHANGE, FEE)], "missing_fee_output", id="fee-sent-to-change"),
        pytest.param([(L1_TREASURY, SWAP + FEE)], "missing_swap_output", id="everything-to-treasury"),
        pytest.param([(L1_DEPOSIT, FEE), (L1_TREASURY, SWAP)], "underpaid_swap_output", id="outputs-swapped"),
        pytest.param(
            [(L1_DEPOSIT, SWAP // 2), (L1_DEPOSIT, SWAP // 2 - 1), (L1_TREASURY, FEE)],
            "underpaid_swap_output",
            id="split-output1-short-by-1",
        ),
        pytest.param(
            [(L1_DEPOSIT, SWAP), (L1_TREASURY, FEE // 2), (L1_TREASURY, FEE // 2 - 1)],
            "underpaid_fee_output",
            id="split-output2-short-by-1",
        ),
    ],
)
async def test_l1_output_tampering_fails_closed(outputs: list[tuple[str, int]], reason: str) -> None:
    proof = await _l1(outputs)
    assert not proof.verified and proof.failure_reason == reason


async def test_l1_treasury_as_deposit_fails_before_any_lookup_and_a_low_quoted_fee_is_checked_as_is() -> None:
    lookup = FakeLookup(_record([(L1_TREASURY, SWAP + FEE)]))
    verifier = KaspaL1SettlementVerifier(lookup)
    same = await verifier.verify(
        buyer_kas_txid=L1_TXID,
        swap_deposit_address=L1_TREASURY,
        treasury_address=L1_TREASURY,
        expected_swap_input_sompi=SWAP,
    )
    assert same.failure_reason == "deposit_equals_treasury"
    cheap = await verifier.verify(
        buyer_kas_txid=L1_TXID,
        swap_deposit_address=L1_DEPOSIT,
        treasury_address=L1_TREASURY,
        expected_swap_input_sompi=SWAP,
        expected_protocol_fee_sompi=FEE - 1,
    )
    # Fee schedule v2: a quoted fee below the legacy floor is checked as-is, so the lookup runs and the record
    # (treasury output only) fails on the missing swap output.
    assert cheap.failure_reason == "missing_swap_output"
    assert lookup.calls == 1


def test_refund_address_cannot_be_the_treasury_or_the_deposit() -> None:
    assert validate_refund_address(REFUND, prefix="kaspatest", treasury_address=TREASURY, deposit_address=DEPOSIT)
    for bad in (TREASURY, TREASURY.upper(), DEPOSIT, DEPOSIT.upper(), REFUND_MAINNET):
        with pytest.raises(InvalidRefundAddressError):
            validate_refund_address(bad, prefix="kaspatest", treasury_address=TREASURY, deposit_address=DEPOSIT)


async def test_router_refuses_deposit_equal_refund_and_treasury_as_deposit() -> None:
    provider = MockSwapProvider(network="kaspa:testnet-10", rate=_rate)
    with pytest.raises((SwapQuoteError, InvalidRefundAddressError)):  # deposit == refund
        await _router_with(provider).open_order(StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, DEPOSIT)

    class TreasuryDepositMock(MockSwapProvider):
        async def create_fixed_order(self, **kwargs: Any) -> SwapOrderResult:
            result = await super().create_fixed_order(**kwargs)
            return result.model_copy(update={"deposit_address": get_settings().kasgate_treasury_address})

    with pytest.raises(SwapQuoteError):  # a provider deposit address that is the KasGate treasury
        await _router_with(TreasuryDepositMock(network="kaspa:testnet-10", rate=_rate)).open_order(
            StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, REFUND
        )


@pytest.mark.parametrize("refund", ["treasury", "deposit", "mainnet"])
async def test_api_refuses_treasury_deposit_or_cross_network_refund_address(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], refund: str
) -> None:
    _install(app)
    address = {"treasury": TREASURY, "deposit": DEPOSIT, "mainnet": REFUND_MAINNET}[refund]
    merchant_id, auth = await _merchant(client, swap_db)
    response = await _create(client, swap_db, merchant_id, auth, buyer_refund_address=address)
    assert response.status_code == 422, response.text
    async with swap_db() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(StablecoinSettlement)
            .where(StablecoinSettlement.merchant_id == merchant_id)
        )
    assert count == 0


def _node(app: FastAPI, by_address: dict[str, list[tuple[str, int]]]) -> FakeUtxos:
    utxos = FakeUtxos(by_address)
    app.state.swap_buyer_verifier = NodeBuyerTxVerifier(utxos)
    return utxos


async def test_node_verifier_unit_tampering_matrix() -> None:
    txid, x, f = "a7" * 32, 80_000_000_000, 1_200_000_000

    async def verify(by_address: dict[str, list[tuple[str, int]]], **kw: Any) -> None:
        args: dict[str, Any] = {
            "tx_id": txid,
            "deposit_address": DEPOSIT,
            "swap_input_sompi": x,
            "treasury_address": TREASURY,
            "protocol_fee_sompi": f,
            "deposit_confirmed_by_provider": False,
            "provider_payin_txid": None,
        }
        args.update(kw)
        await NodeBuyerTxVerifier(FakeUtxos(by_address)).verify(**args)

    await verify({DEPOSIT: [(txid, x)], TREASURY: [(txid, f)]})
    attacks: list[dict[str, list[tuple[str, int]]]] = [
        {DEPOSIT: [(txid, x - 1)], TREASURY: [(txid, f)]},  # output 1 short by one sompi
        {DEPOSIT: [(txid, x)], TREASURY: [(txid, f - 1)]},  # output 2 short by one sompi
        {DEPOSIT: [(txid, x + f)]},  # fee omitted
        {DEPOSIT: [(txid, f)], TREASURY: [(txid, x)]},  # outputs swapped
        {TREASURY: [(txid, f), (txid, x)]},  # both to treasury
        {DEPOSIT_MAINNET: [(txid, x)], TREASURY: [(txid, f)]},  # output 1 on the mainnet twin
        {DEPOSIT: [("a8" * 32, x)], TREASURY: [(txid, f)]},  # output 1 from another transaction
    ]
    for by_address in attacks:
        with pytest.raises(PaymentVerificationError):
            await verify(by_address)


TAMPER_CASES = {
    "output1-minus-1-sompi": lambda d, t: {
        TREASURY: [(t, d["protocol_fee_sompi"])],
        d["swap_deposit_address"]: [(t, d["swap_input_sompi"] - 1)],
    },
    "output2-minus-1-sompi": lambda d, t: {
        TREASURY: [(t, d["protocol_fee_sompi"] - 1)],
        d["swap_deposit_address"]: [(t, d["swap_input_sompi"])],
    },
    "fee-omitted": lambda d, t: {d["swap_deposit_address"]: [(t, d["swap_input_sompi"] + d["protocol_fee_sompi"])]},
    "outputs-swapped": lambda d, t: {
        TREASURY: [(t, d["swap_input_sompi"])],
        d["swap_deposit_address"]: [(t, d["protocol_fee_sompi"])],
    },
    "all-to-treasury": lambda d, t: {TREASURY: [(t, d["protocol_fee_sompi"]), (t, d["swap_input_sompi"])]},
}


@pytest.mark.parametrize("attack", sorted(TAMPER_CASES))
async def test_api_tampered_outputs_are_refused_released_and_retryable(
    client: httpx.AsyncClient,
    app: FastAPI,
    swap_db: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
    signed: None,
    attack: str,
) -> None:
    override_settings(swap_protocol_fee_bps="75")
    _install(app)
    merchant_id, auth, data = await _settlement(client, swap_db)
    assert data["swap_deposit_address"] == DEPOSIT and data["treasury_address"] == TREASURY
    bad_txid = _hex(f"tamper-{attack}")
    _node(app, TAMPER_CASES[attack](data, bad_txid))
    refused = await _pay(client, auth, data["id"], bad_txid)
    assert refused.status_code in (409, 422), refused.text
    assert refused.json()["error"] in ("invalid_payment", "payment_not_found")
    row = await _row(swap_db, data["id"])
    assert row.buyer_kas_txid is None and row.status == "waiting"
    assert await _locks_held(redis, bad_txid) == [False, False, False]
    assert (await _pay_order(swap_db, data["session_id"])).reconciliation_status == "pending"
    assert await _events_of(swap_db, merchant_id) == []

    good = _hex(f"good-{attack}")
    _node(
        app,
        {TREASURY: [(good, data["protocol_fee_sompi"])], DEPOSIT: [(good, data["swap_input_sompi"])]},
    )
    paid = await _pay(client, auth, data["id"], good)
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "finished" and paid.json()["buyer_kas_txid"] == good


# ============================================================================== 2. spoofed provider replies


SPOOFS: dict[str, dict[str, Any]] = {
    "payout_address": {"payout_address": "0x" + "ee" * 20},
    "payout_address_case": {"payout_address": "0x" + "C4" * 20},
    "expected_payout_amount": {"expected_payout_amount": Decimal("9.999999")},
    "deposit_address": {"deposit_address": DEPOSIT_MAINNET},
    "deposit_amount_sompi": {"deposit_amount_sompi": -1},
    "swap_tx_hash": {"swap_tx_hash": "ff" * 32},
    "rail": {"rail": StablecoinRail.TRON_USDT},
    "swap_order_id": {"swap_order_id": "mock-hijacked"},
}


@pytest.mark.parametrize("field", sorted(SPOOFS))
async def test_spoofed_status_reply_fails_closed_without_settling(
    client: httpx.AsyncClient,
    app: FastAPI,
    swap_db: async_sessionmaker[AsyncSession],
    redis: Any,
    signed: None,
    field: str,
) -> None:
    mock = _install(app, TamperedMock(network="kaspa:testnet-10", rate=_rate))
    tamper = dict(SPOOFS[field])
    merchant_id, auth, data = await _settlement(client, swap_db)
    if field == "deposit_amount_sompi":
        tamper = {"deposit_amount_sompi": data["swap_input_sompi"] - 1}
    if field == "payout_address_case":
        # EVM addresses are case-insensitive: a checksum-cased echo of OUR payout address is the same address.
        tamper = {"payout_address": USDC_PAYOUT.upper().replace("0X", "0x")}
    assert isinstance(mock, TamperedMock)
    mock.tamper = tamper
    app.state.swap_buyer_verifier = SlowVerifier()
    txid = _hex(f"spoof-{field}")
    paid = await _pay(client, auth, data["id"], txid)
    if field == "swap_order_id":
        # A reply for another order is refused by the router itself: nothing is applied, nothing settles.
        assert paid.status_code == 502 and paid.json()["error"] == "swap_quote_failed", paid.text
        assert (await _row(swap_db, data["id"])).status != "finished"
        assert (await _pay_order(swap_db, data["session_id"])).reconciliation_status != "stablecoin_settled"
        assert "pay.stablecoin_settled" not in await _events_of(swap_db, merchant_id)
        return
    assert paid.status_code == 200, paid.text
    out = paid.json()
    order = await _pay_order(swap_db, data["session_id"])
    if field == "payout_address_case":
        assert out["status"] == "finished"
        return
    assert out["status"] == "failed" and out["error_code"] == "provider_status_mismatch", out
    assert out["merchant_stablecoin_tx_hash"] is None and out["receipt"] is None
    row = await _row(swap_db, data["id"])
    assert row.merchant_payout_address == USDC_PAYOUT and row.swap_deposit_address == DEPOSIT
    assert row.swap_input_sompi == data["swap_input_sompi"] and row.rail == "base:usdc"
    assert order.reconciliation_status != "stablecoin_settled"
    assert "pay.stablecoin_settled" not in await _events_of(swap_db, merchant_id)
    # Terminal: a later honest reply can not resurrect the settlement.
    mock.tamper = {}
    assert (await _sync(client, auth, data["id"])).json()["status"] == "failed"


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param({"payout_address": "0x" + "ee" * 20}, id="payout_address"),
        pytest.param({"deposit_address": DEPOSIT_MAINNET}, id="deposit_address"),
        pytest.param({"expected_payout_amount": Decimal("9.99")}, id="payout_amount"),
        pytest.param({"swap_tx_hash": "ff" * 32}, id="payin_hash"),
    ],
)
async def test_spoofed_pre_verification_peek_cannot_vouch_for_a_fee_only_transaction(
    client: httpx.AsyncClient,
    app: FastAPI,
    swap_db: async_sessionmaker[AsyncSession],
    redis: Any,
    override_settings: SettingsOverride,
    tamper: dict[str, Any],
) -> None:
    override_settings(swap_protocol_fee_bps="75")
    mock = PeekSpoofMock(network="kaspa:testnet-10", rate=_rate)
    _install(app, mock)
    merchant_id, auth, data = await _settlement(client, swap_db)
    txid = _hex(f"peek-{sorted(tamper)[0]}")
    # The provider claims the deposit is in (finished, payin hash == txid) but one bound field is forged.
    mock.tamper = {"status": SwapOrderStatus.FINISHED, "swap_tx_hash": txid, **tamper}
    _node(app, {TREASURY: [(txid, data["protocol_fee_sompi"])]})  # fee output only; the deposit is "swept"
    refused = await _pay(client, auth, data["id"], txid)
    assert refused.status_code in (409, 422), refused.text
    row = await _row(swap_db, data["id"])
    assert row.buyer_kas_txid is None and row.status == "waiting"
    assert await _locks_held(redis, txid) == [False, False, False]


async def test_payout_hash_reuse_and_case_variants_never_settle_two_orders(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], signed: None
) -> None:
    mock = PayoutHashMock(network="kaspa:testnet-10", rate=_rate)
    mock.payout_hashes = {}
    _install(app, mock)
    app.state.swap_buyer_verifier = SlowVerifier()
    payout = "0x" + _hex("payout-reuse")
    first_merchant, first_auth, first = await _settlement(client, swap_db)
    mock.payout_hashes[first["swap_order_id"]] = payout
    paid = await _pay(client, first_auth, first["id"], _hex("reuse-buyer-0"))
    assert paid.json()["status"] == "finished" and paid.json()["merchant_stablecoin_tx_hash"] == payout

    variants = [payout, payout.upper().replace("0X", "0x"), "0X" + payout[2:], "0x" + payout[2:].upper()]
    for i, variant in enumerate(variants, start=1):
        merchant_id, auth, data = await _settlement(client, swap_db)
        mock.payout_hashes[data["swap_order_id"]] = variant
        out = (await _pay(client, auth, data["id"], _hex(f"reuse-buyer-{i}"))).json()
        assert out["status"] == "failed" and out["error_code"] == "duplicate_payout_tx_hash", (variant, out)
        assert out["merchant_stablecoin_tx_hash"] is None and out["receipt"] is None
        assert (await _pay_order(swap_db, data["session_id"])).reconciliation_status != "stablecoin_settled"
        assert "pay.stablecoin_settled" not in await _events_of(swap_db, merchant_id)
    async with swap_db() as db:
        holders = await db.scalar(
            select(func.count())
            .select_from(StablecoinSettlement)
            .where(func.lower(StablecoinSettlement.merchant_stablecoin_tx_hash) == payout)
        )
    assert holders == 1


async def test_finding_0x_stripped_payout_hash_variant_is_detected_as_reuse(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], signed: None
) -> None:
    mock = PayoutHashMock(network="kaspa:testnet-10", rate=_rate)
    mock.payout_hashes = {}
    _install(app, mock)
    app.state.swap_buyer_verifier = SlowVerifier()
    payout = "0x" + _hex("payout-0x-strip")
    _, auth_a, a = await _settlement(client, swap_db)
    mock.payout_hashes[a["swap_order_id"]] = payout
    assert (await _pay(client, auth_a, a["id"], _hex("strip-a"))).json()["status"] == "finished"
    _, auth_b, b = await _settlement(client, swap_db)
    mock.payout_hashes[b["swap_order_id"]] = payout[2:]
    out = (await _pay(client, auth_b, b["id"], _hex("strip-b"))).json()
    assert out["error_code"] == "duplicate_payout_tx_hash"


async def test_concurrent_payout_hash_reuse_settles_exactly_one(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], signed: None
) -> None:
    mock = PayoutHashMock(network="kaspa:testnet-10", rate=_rate)
    mock.payout_hashes = {}
    _install(app, mock)
    app.state.swap_buyer_verifier = SlowVerifier(delay=0.01)
    payout = "0x" + _hex("payout-race")
    parties = [await _settlement(client, swap_db) for _ in range(4)]
    for i, (_, _, data) in enumerate(parties):
        mock.payout_hashes[data["swap_order_id"]] = payout if i % 2 == 0 else payout.upper().replace("0X", "0x")
    results = await asyncio.gather(
        *(_pay(client, auth, data["id"], _hex(f"race-buyer-{i}")) for i, (_, auth, data) in enumerate(parties))
    )
    outs = [r.json() for r in results]
    assert sorted(o["status"] for o in outs) == ["failed", "failed", "failed", "finished"], outs
    assert {o["error_code"] for o in outs if o["status"] == "failed"} == {"duplicate_payout_tx_hash"}
    settled = 0
    for _, _, data in parties:
        settled += (await _pay_order(swap_db, data["session_id"])).reconciliation_status == "stablecoin_settled"
    assert settled == 1


async def test_mock_destination_verifier_replay_and_tamper_matrix(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], signed: None
) -> None:
    mock = PayoutHashMock(network="kaspa:testnet-10", rate=_rate)
    mock.payout_hashes = {}
    _install(app, mock)
    app.state.swap_buyer_verifier = SlowVerifier()
    payout = "0x" + _hex("destination-arrival")
    _, auth, data = await _settlement(client, swap_db)
    mock.payout_hashes[data["swap_order_id"]] = payout
    out = (await _pay(client, auth, data["id"], _hex("destination-buyer"))).json()
    assert out["status"] == "finished"
    amount = usdc_decimal_to_atomic(Decimal(out["merchant_payout_usd"]), rounding="up")

    dest = MockDestinationVerifier()
    dest.register_arrival(tx_hash=payout, recipient=USDC_PAYOUT, amount_atomic=amount)
    proof = await dest.verify_arrival(
        tx_hash=out["merchant_stablecoin_tx_hash"],
        merchant_destination_address=USDC_PAYOUT,
        expected_amount_atomic=amount,
    )
    assert proof.verified and proof.tx_hash == payout[2:]
    # Every spelling of the payout hash is ONE transfer to the destination verifier ...
    for variant in (payout.upper().replace("0X", "0x"), "0X" + payout[2:], payout[2:], payout[2:].upper()):
        again = await dest.verify_arrival(
            tx_hash=variant,
            merchant_destination_address=USDC_PAYOUT.upper().replace("0X", "0x"),
            expected_amount_atomic=amount,
        )
        assert again.verified and again.tx_hash == proof.tx_hash
    # ... and re-registering it with other contents (a forged second arrival) is refused.
    with pytest.raises(Exception, match="already registered"):
        dest.register_arrival(
            tx_hash=payout.upper().replace("0X", "0x"), recipient=USDC_PAYOUT, amount_atomic=amount + 1
        )

    async def check(**kw: Any) -> str | None:
        args: dict[str, Any] = {
            "tx_hash": payout,
            "merchant_destination_address": USDC_PAYOUT,
            "expected_amount_atomic": amount,
        }
        args.update(kw)
        return (await dest.verify_arrival(**args)).failure_reason

    assert await check(merchant_destination_address="0x" + "ee" * 20) == "no_matching_transfer"
    assert await check(expected_amount_atomic=amount + 1) == "underpaid"
    assert await check(tx_hash="0x" + _hex("never-paid")) == "tx_not_found"
    assert await check(tx_hash="0x" + "ab" * 31) == "invalid_tx_hash"
    assert await check(min_confirmations=10**6) == "insufficient_confirmations"
    assert await check(expected_sender="0x" + "dd" * 20) == "no_matching_transfer"
    for rail in sorted(FORBIDDEN_RAILS):
        with pytest.raises(ValueError):
            MockDestinationVerifier(rail=rail)
    with pytest.raises(ValueError):
        MockDestinationVerifier(token_contract=BASE_USDC_CONTRACT.upper().replace("0X", "0x"))


# ============================================================================== 3. beta caps


async def _fill(
    client: httpx.AsyncClient,
    maker: async_sessionmaker[AsyncSession],
    merchant_id: uuid.UUID,
    auth: dict[str, str],
    count: int,
    amount: str = "250.00",
) -> None:
    for _ in range(count):
        response = await _create(client, maker, merchant_id, auth, amount)
        assert response.status_code == 201, response.text


def test_beta_cap_defaults_are_250_2500_10000() -> None:
    settings = get_settings()
    caps = (
        settings.swap_beta_max_checkout_usd,
        settings.swap_beta_daily_merchant_cap_usd,
        settings.swap_beta_daily_global_cap_usd,
    )
    assert tuple(Decimal(str(cap)) for cap in caps) == (Decimal("250"), Decimal("2500"), Decimal("10000"))


async def test_single_checkout_cap_boundary(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession]
) -> None:
    _install(app)
    merchant_id, auth = await _merchant(client, swap_db)
    for amount in ("250.01", "251", "1000000"):
        over = await _create(client, swap_db, merchant_id, auth, amount)
        assert over.status_code == 422 and over.json()["error"] == "swap_cap_exceeded", (amount, over.text)
        quote = await client.post(
            "/v1/pay/stablecoin/quote",
            json={"settlement_rail": "base:usdc", "merchant_payout_usd": amount},
            headers=auth,
        )
        assert quote.status_code == 422, amount
    assert (await _create(client, swap_db, merchant_id, auth, "250.00")).status_code == 201


async def test_merchant_daily_cap_boundary(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession]
) -> None:
    _install(app)
    merchant_id, auth = await _merchant(client, swap_db)
    await _fill(client, swap_db, merchant_id, auth, 9)
    await _fill(client, swap_db, merchant_id, auth, 1, "245.00")
    last = await _create(client, swap_db, merchant_id, auth, "5.00")  # exactly $2,500.00
    assert last.status_code == 201, last.text
    blocked = await _create(client, swap_db, merchant_id, auth, "5.00")
    assert blocked.status_code == 422 and "merchant" in blocked.json()["message"]
    other, other_auth = await _merchant(client, swap_db)  # the cap is per merchant
    assert (await _create(client, swap_db, other, other_auth, "250.00")).status_code == 201


async def test_global_daily_cap_boundary(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession]
) -> None:
    _install(app)
    for _ in range(4):
        merchant_id, auth = await _merchant(client, swap_db)
        await _fill(client, swap_db, merchant_id, auth, 10)  # 4 x $2,500 = $10,000.00 exactly
    fresh, fresh_auth = await _merchant(client, swap_db)
    blocked = await _create(client, swap_db, fresh, fresh_auth, "0.01")
    assert blocked.status_code == 422 and "global" in blocked.json()["message"]


async def test_concurrent_race_cannot_exceed_the_merchant_cap(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession]
) -> None:
    _install(app)
    merchant_id, auth = await _merchant(client, swap_db)
    bodies = [_body(await _order(swap_db, merchant_id, "250.00")) for _ in range(14)]
    responses = await asyncio.gather(*(client.post(SETTLEMENTS, json=body, headers=auth) for body in bodies))
    codes = sorted(r.status_code for r in responses)
    assert codes == [201] * 10 + [422] * 4, codes
    async with swap_db() as db:
        total = await db.scalar(
            select(func.sum(StablecoinSettlement.merchant_payout_usd)).where(
                StablecoinSettlement.merchant_id == merchant_id
            )
        )
    assert Decimal(total) == Decimal("2500.00")


async def test_concurrent_race_cannot_exceed_the_global_cap(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession]
) -> None:
    _install(app)
    requests: list[tuple[dict[str, str], dict[str, str]]] = []
    for _ in range(5):
        merchant_id, auth = await _merchant(client, swap_db)
        requests += [(_body(await _order(swap_db, merchant_id, "250.00")), auth) for _ in range(9)]
    responses = await asyncio.gather(*(client.post(SETTLEMENTS, json=body, headers=auth) for body, auth in requests))
    codes = sorted(r.status_code for r in responses)
    assert codes == [201] * 40 + [422] * 5, codes
    assert {r.json()["error"] for r in responses if r.status_code == 422} == {"swap_cap_exceeded"}
    async with swap_db() as db:
        total = await db.scalar(select(func.sum(StablecoinSettlement.merchant_payout_usd)))
    assert Decimal(total) == Decimal("10000.00")


async def test_concurrent_over_cap_single_checkouts_all_fail(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession]
) -> None:
    _install(app)
    merchant_id, auth = await _merchant(client, swap_db)
    bodies = [_body(await _order(swap_db, merchant_id, "250.01")) for _ in range(6)]
    responses = await asyncio.gather(*(client.post(SETTLEMENTS, json=body, headers=auth) for body in bodies))
    assert [r.status_code for r in responses] == [422] * 6


# ============================================================================== 4. cross-network / cross-rail / replay


async def test_l1_cross_network_replay_fails_closed() -> None:
    good = [(L1_DEPOSIT, SWAP), (L1_TREASURY, FEE)]
    # A testnet-10 verifier fed mainnet addresses, or a mainnet lookup (or vice versa), never verifies.
    assert (await _l1(good, deposit=DEPOSIT_MAINNET)).failure_reason in ("wrong_network", "network_mismatch")
    assert (await _l1(good, treasury=TREASURY_MAINNET)).failure_reason in ("wrong_network", "network_mismatch")
    assert (await _l1(good, lookup_network="kaspa:mainnet")).failure_reason == "network_mismatch"
    mainnet_good = [(OTHER_MAINNET, SWAP), (TREASURY_MAINNET, FEE)]
    lookup = FakeLookup(_record(mainnet_good), network_id="kaspa:testnet-10")
    proof = await KaspaL1SettlementVerifier(lookup, network="kaspa:mainnet").verify(
        buyer_kas_txid=L1_TXID,
        swap_deposit_address=OTHER_MAINNET,
        treasury_address=TREASURY_MAINNET,
        expected_swap_input_sompi=SWAP,
    )
    assert proof.failure_reason == "network_mismatch" and lookup.calls == 0


async def test_mock_provider_and_router_refuse_mainnet() -> None:
    with pytest.raises(SwapProviderUnavailableError):
        MockSwapProvider(network="kaspa:mainnet", rate=_rate)

    class MainnetDepositMock(MockSwapProvider):
        async def create_fixed_order(self, **kwargs: Any) -> SwapOrderResult:
            result = await super().create_fixed_order(**kwargs)
            return result.model_copy(update={"deposit_address": DEPOSIT_MAINNET})

    with pytest.raises(SwapQuoteError):
        await _router_with(MainnetDepositMock(network="kaspa:testnet-10", rate=_rate)).open_order(
            StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, REFUND
        )
    with pytest.raises(InvalidRefundAddressError):
        await _router_with(MockSwapProvider(network="kaspa:testnet-10", rate=_rate)).open_order(
            StablecoinRail.BASE_USDC, Decimal("10"), USDC_PAYOUT, REFUND_MAINNET
        )


@pytest.mark.parametrize(
    ("rail", "payout"),
    [
        pytest.param("base:usdc", TRON_PAYOUT, id="tron-address-on-base"),
        pytest.param("tron:usdt", USDC_PAYOUT, id="evm-address-on-tron"),
        pytest.param("base:usdc", DEPOSIT, id="kaspa-address-on-base"),
        pytest.param("tron:usdt", TREASURY, id="kaspa-address-on-tron"),
    ],
)
async def test_cross_rail_payout_address_is_refused(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], rail: str, payout: str
) -> None:
    _install(app)
    merchant_id, auth = await _merchant(client, swap_db)
    response = await _create(client, swap_db, merchant_id, auth, settlement_rail=rail, merchant_payout_address=payout)
    assert response.status_code == 422, response.text


async def test_cross_rail_status_reply_cannot_switch_a_tron_settlement_to_base(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], signed: None,
    legacy_tron_rail: None,
) -> None:
    mock = TamperedMock(network="kaspa:testnet-10", rate=_rate)
    mock.tamper = {"rail": StablecoinRail.BASE_USDC, "payout_address": USDC_PAYOUT}
    _install(app, mock)
    app.state.swap_buyer_verifier = SlowVerifier()
    _, auth, data = await _settlement(client, swap_db, settlement_rail="tron:usdt", merchant_payout_address=TRON_PAYOUT)
    out = (await _pay(client, auth, data["id"], _hex("cross-rail"))).json()
    assert out["status"] == "failed" and out["error_code"] == "provider_status_mismatch"
    assert (await _row(swap_db, data["id"])).rail == "tron:usdt"


async def test_a_txid_settled_once_can_not_be_replayed_by_another_merchant_or_an_order(
    client: httpx.AsyncClient, app: FastAPI, swap_db: async_sessionmaker[AsyncSession], redis: Any, signed: None,
    legacy_tron_rail: None,
) -> None:
    _install(app)
    app.state.swap_buyer_verifier = SlowVerifier()
    txid = _hex("replay-once")
    _, auth_a, a = await _settlement(client, swap_db)
    assert (await _pay(client, auth_a, a["id"], txid)).json()["status"] == "finished"
    _, auth_b, b = await _settlement(client, swap_db, settlement_rail="tron:usdt", merchant_payout_address=TRON_PAYOUT)
    replay = await _pay(client, auth_b, b["id"], txid)  # another merchant, another rail
    assert replay.status_code == 409 and replay.json()["error"] == "txid_already_used"
    assert (await _row(swap_db, b["id"])).buyer_kas_txid is None
    # A txid already recorded on a direct-KAS Pay order is equally burnt for the stablecoin rail.
    merchant_c, auth_c = await _merchant(client, swap_db)
    direct_session = await _order(swap_db, merchant_c)
    burnt = _hex("replay-direct-kas")
    async with swap_db() as db:
        await db.execute(update(PayOrder).where(PayOrder.session_id == direct_session).values(kas_tx_id=burnt))
        await db.commit()
    created = await _create(client, swap_db, merchant_c, auth_c)
    replay_direct = await _pay(client, auth_c, created.json()["id"], burnt)
    assert replay_direct.status_code == 409 and replay_direct.json()["error"] == "txid_already_used"
    assert await _locks_held(redis, burnt) == [False, False, False]


@pytest.mark.parametrize("delay", [0.0, 0.02])
async def test_same_buyer_txid_replayed_concurrently_across_two_settlements(
    client: httpx.AsyncClient,
    app: FastAPI,
    swap_db: async_sessionmaker[AsyncSession],
    redis: Any,
    signed: None,
    delay: float,
) -> None:
    _install(app)
    verifier = SlowVerifier(delay=delay)
    app.state.swap_buyer_verifier = verifier
    txid = _hex(f"concurrent-replay-{delay}")
    _, auth_a, a = await _settlement(client, swap_db)
    _, auth_b, b = await _settlement(client, swap_db)
    results = await asyncio.gather(_pay(client, auth_a, a["id"], txid), _pay(client, auth_b, b["id"], txid))
    assert sorted(r.status_code for r in results) == [200, 409], [r.text for r in results]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["error"] == "txid_already_used"
    assert verifier.calls == [txid]
    async with swap_db() as db:
        bound = await db.scalar(
            select(func.count()).select_from(StablecoinSettlement).where(StablecoinSettlement.buyer_kas_txid == txid)
        )
    assert bound == 1


async def _direct_kas_session(
    client: httpx.AsyncClient, redis: Any, merchant_id: uuid.UUID, auth: dict[str, str], session_id: str
) -> Any:
    """A stale direct-KAS checkout write of the same order (what the KAS /confirm path persists at settle time)."""
    from app.pay_checkout import PaySession, session_key

    created = await client.post(
        "/v1/pay/sessions",
        json={
            "merchant_id": str(merchant_id),
            "item_name": "Sticker",
            "amount_usd": "10.00",
            "settlement_asset": "KAS",
            "settlement_chain": "kaspa",
            "settlement_address": REFUND,
        },
        headers=auth,
    )
    assert created.status_code == 201, created.text
    raw = await redis.get(session_key(created.json()["session_id"]))
    direct = "ee" * 31 + uuid.uuid4().hex[:2]
    return PaySession.model_validate_json(raw).model_copy(
        update={
            "session_id": session_id,
            "status": "settled",
            "reconciliation_status": "reconciled",
            "kas_tx_id": direct,
            "settlement_tx_hash": direct,
        }
    )


async def _assert_exactly_one_settlement(
    maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, data: dict[str, Any], stablecoin_txid: str
) -> str:
    order = await _pay_order(maker, data["session_id"])
    row = await _row(maker, data["id"])
    events = await _events_of(maker, merchant_id)
    stablecoin_won = order.reconciliation_status == "stablecoin_settled"
    direct_won = order.reconciliation_status == "reconciled"
    assert stablecoin_won != direct_won, (order.status, order.reconciliation_status, row.status)
    assert order.status == "settled"
    if stablecoin_won:
        assert order.kas_tx_id == stablecoin_txid and row.status == "finished"
        assert "pay.reconciled" not in events and events.count("pay.stablecoin_settled") == 1
        return "stablecoin"
    assert order.kas_tx_id != stablecoin_txid
    assert row.status != "finished" and row.receipt_proof is None
    assert "pay.stablecoin_settled" not in events
    return "direct"


@pytest.mark.parametrize("delay", [0.0, 0.005, 0.03])
async def test_direct_kas_vs_stablecoin_race_at_bind_time(
    client: httpx.AsyncClient,
    app: FastAPI,
    swap_db: async_sessionmaker[AsyncSession],
    redis: Any,
    signed: None,
    delay: float,
) -> None:
    from app.pay_orders import persist_order

    _install(app)
    app.state.swap_buyer_verifier = SlowVerifier(delay=delay)
    merchant_id, auth, data = await _settlement(client, swap_db)
    stale = await _direct_kas_session(client, redis, merchant_id, auth, data["session_id"])
    txid = _hex(f"bind-race-{delay}")
    paid, _ = await asyncio.gather(
        _pay(client, auth, data["id"], txid),
        persist_order(swap_db, stale, ["pay.kas_confirmed", "pay.reconciled"], strict=True),
    )
    assert paid.status_code in (200, 409), paid.text
    if paid.status_code == 409:
        assert paid.json()["error"] == "order_already_settled"
    winner = await _assert_exactly_one_settlement(swap_db, merchant_id, data, txid)
    # Re-running either side afterwards changes nothing.
    await persist_order(swap_db, stale, ["pay.kas_confirmed", "pay.reconciled"], strict=True)
    if paid.status_code == 200:
        await _sync(client, auth, data["id"])
    assert await _assert_exactly_one_settlement(swap_db, merchant_id, data, txid) == winner


@pytest.mark.parametrize("delay", [0.0, 0.01])
async def test_direct_kas_vs_stablecoin_race_at_sync_time(
    client: httpx.AsyncClient,
    app: FastAPI,
    swap_db: async_sessionmaker[AsyncSession],
    redis: Any,
    signed: None,
    delay: float,
) -> None:
    from app.pay_orders import persist_order

    _install(app, steps_to_finish=2)
    app.state.swap_buyer_verifier = SlowVerifier()
    merchant_id, auth, data = await _settlement(client, swap_db)
    stale = await _direct_kas_session(client, redis, merchant_id, auth, data["session_id"])
    txid = _hex(f"sync-race-{delay}")
    paid = await _pay(client, auth, data["id"], txid)
    assert paid.status_code == 200 and paid.json()["status"] != "finished", paid.text

    async def direct() -> None:
        if delay:
            await asyncio.sleep(delay)
        await persist_order(swap_db, stale, ["pay.kas_confirmed", "pay.reconciled"], strict=True)

    synced, _ = await asyncio.gather(_sync(client, auth, data["id"]), direct())
    assert synced.status_code == 200, synced.text
    for _ in range(2):
        await _sync(client, auth, data["id"])
    winner = await _assert_exactly_one_settlement(swap_db, merchant_id, data, txid)
    if winner == "direct":
        row = await _row(swap_db, data["id"])
        assert row.status == "failed" and row.error_code == "order_already_settled"


# ============================================================================== 5. SDK -> verifier wire compatibility


def _buyer_sdk() -> Any:
    """The Python buyer SDK straight from the repo (it is not installed in the gateway environment)."""
    import sys
    from pathlib import Path

    sdk_dir = str(Path(__file__).resolve().parents[3] / "packages" / "buyer-sdk")
    if sdk_dir not in sys.path:
        sys.path.insert(0, sdk_dir)
    import kasgate_client.atomic as atomic

    return atomic


@pytest.mark.parametrize("swap", [30_000_000, 8_040_201_006, 123_456_789_012], ids=["tiny", "odd", "large"])
async def test_sdk_built_two_output_tx_passes_the_l1_settlement_verifier(swap: int) -> None:
    """A REAL transaction built and signed by the buyer SDK is accepted by the production L1 verifier (exact sompi,
    exact scripts, change last), and the same transaction fails it the moment either output is off by one sompi."""
    from app.settlement_verifier.kaspa_l1 import default_protocol_fee_sompi

    atomic = _buyer_sdk()
    key = PrivateKey("11" * 32)
    payer = key.to_address("testnet").to_string()
    fee = default_protocol_fee_sompi(swap)
    funds = swap + fee + 50_000_000_000
    utxo = {
        "address": payer,
        "outpoint": {"transactionId": "aa" * 32, "index": 0},
        "amount": funds,
        "scriptPublicKey": {"version": 0, "script": str(pay_to_address_script(Address(payer)).script)},
        "blockDaaScore": 1000,
        "isCoinbase": False,
        "covenantId": None,
    }
    payment = atomic.build_atomic_two_output_transaction(
        private_key=key,
        network="kaspa:testnet-10",
        utxo_entries=[utxo],
        deposit_address=L1_DEPOSIT,
        swap_input_sompi=swap,
        treasury_address=L1_TREASURY,
        protocol_fee_sompi=fee,
    )
    built = payment.transaction.outputs
    assert [int(o.value) for o in built[:2]] == [swap, fee] and len(built) == 3
    addresses = [L1_DEPOSIT, L1_TREASURY, payer]
    record = KaspaTxRecord(
        txid=payment.tx_id,
        outputs=tuple(
            KaspaTxOutput(
                index=i,
                amount_sompi=int(o.value),
                address=addresses[i],
                script_public_key=str(o.script_public_key.script).lower(),
                script_version=int(o.script_public_key.version),
            )
            for i, o in enumerate(built)
        ),
        is_accepted=True,
        accepting_block_hash=L1_BLOCK,
        daa_score=L1_DAA,
    )

    async def verify(rec: KaspaTxRecord, expected_swap: int = swap, expected_fee: int = fee) -> L1SettlementProof:
        return await KaspaL1SettlementVerifier(FakeLookup(rec)).verify(
            buyer_kas_txid=payment.tx_id,
            swap_deposit_address=L1_DEPOSIT,
            treasury_address=L1_TREASURY,
            expected_swap_input_sompi=expected_swap,
            expected_protocol_fee_sompi=expected_fee,
        )

    proof = await verify(record)
    assert proof.verified and proof.failure_reason is None
    assert (proof.swap_output_sompi, proof.fee_output_sompi) == (swap, fee)
    assert not (await verify(record, expected_swap=swap + 1)).verified
    assert not (await verify(record, expected_fee=fee + 1)).verified
