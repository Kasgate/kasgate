"""kasgate-channels-v1 (02): params, open verification, voucher header/check, status helpers and the spend watcher.

Offline: the node and the public REST API are mocked; the covenant is compiled with the real pinned compiler.
"""

import asyncio
import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from kaspa import PrivateKey

from app.bip340 import public_key_from_secret, sign_schnorr
from app.channels import (
    MAX_MINER_FEE_SOMPI,
    SOURCE_SHA256,
    ChannelError,
    ChannelOpenIn,
    ChannelParamsOut,
    ChannelSnapshot,
    FundingOutput,
    OpenChannelRef,
    PublicApiLookup,
    SpendingTx,
    VoucherIn,
    VoucherRejected,
    assert_channels_allowed,
    channel_address,
    channel_params,
    check_voucher,
    classify_spend,
    closable,
    close_by,
    close_fee,
    covenant,
    decode_voucher_header,
    expected_script_public_key,
    merchant_xonly_pubkey,
    run_channel_watcher,
    verify_open,
    watch_once,
)
from app.channels.voucher import ChannelNetwork, voucher_digest
from app.channels.watcher import _address
from app.payments import RpcUnavailableError

SPENDS = json.loads((Path(__file__).parent / "fixtures" / "channels_tn10_spends.json").read_text())
MERCHANT_SECRET = bytes.fromhex("11" * 32)
BUYER_SECRET = bytes.fromhex("22" * 32)
OTHER_SECRET = bytes.fromhex("33" * 32)
TREASURY_SECRET = bytes.fromhex("44" * 32)
MERCHANT_ADDRESS = PrivateKey(MERCHANT_SECRET.hex()).to_public_key().to_address("testnet").to_string()
TREASURY_ADDRESS = PrivateKey(TREASURY_SECRET.hex()).to_public_key().to_address("testnet").to_string()
BUYER_PUB = public_key_from_secret(BUYER_SECRET)
OTHER_PUB = public_key_from_secret(OTHER_SECRET)
FUNDING_TXID = "ab" * 32
COVENANT_ID = "cd" * 32
PRICE = 1_000_000
CAPACITY = 500_000_000


@dataclass
class Endpoint:
    slug: str = "weather"
    price_sompi: int | None = PRICE
    channel_price_sompi: int | None = None


@dataclass
class Settings:
    kaspa_network: str = "kaspa:testnet-10"
    kasgate_treasury_address: str = TREASURY_ADDRESS
    channels_enabled: bool = True


def params() -> ChannelParamsOut:
    return channel_params(Endpoint(), MERCHANT_ADDRESS, Settings())


def utxo_entry(
    spk_hex: str, *, amount: int = CAPACITY, covenant_id: str | None = COVENANT_ID, as_dict: bool = True
) -> dict[str, Any]:
    spk: object = {"version": int(spk_hex[:4], 16), "script": spk_hex[4:]} if as_dict else spk_hex
    return {
        "address": "kaspatest:x",
        "outpoint": {"transactionId": FUNDING_TXID, "index": 0},
        "utxoEntry": {
            "amount": amount,
            "scriptPublicKey": spk,
            "blockDaaScore": 1_000_000,
            "isCoinbase": False,
            "covenantId": covenant_id,
        },
    }


@dataclass
class FakeNode:
    responses: list[list[dict[str, Any]] | Exception] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    by_address: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        self.calls.append(address)
        if self.by_address:
            return self.by_address.get(address, [])
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def virtual_daa_score(self) -> int:
        return 1_000_100


@dataclass
class FakeLookup:
    funding: FundingOutput | None = None
    spends: dict[str, SpendingTx | Exception] = field(default_factory=dict)

    async def funding_output(self, tx_id: str, index: int) -> FundingOutput | None:
        return self.funding

    async def spending_tx(self, address: str, tx_id: str, index: int) -> SpendingTx | None:
        item = self.spends.get(tx_id)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def open_body(**overrides: Any) -> ChannelOpenIn:
    data: dict[str, Any] = {
        "slug": "weather",
        "funding_txid": FUNDING_TXID,
        "output_index": 0,
        "buyer_pubkey": BUYER_PUB.hex(),
        "capacity_sompi": CAPACITY,
    }
    data.update(overrides)
    return ChannelOpenIn.model_validate(data)


async def run_open(node: FakeNode, lookup: FakeLookup | None = None, **body: Any) -> Any:
    clock = FakeClock()
    return await verify_open(
        node, lookup or FakeLookup(), params(), open_body(**body), sleep=clock.sleep, clock=clock
    ), clock


# --- pinned source / params -----------------------------------------------------------------------------------------


def test_source_hash_is_pinned_and_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert SOURCE_SHA256 == "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
    tampered = tmp_path / "channel.sil"
    tampered.write_bytes(covenant.SOURCE_PATH.read_bytes() + b"\n")
    monkeypatch.setattr(covenant, "SOURCE_PATH", tampered)
    with pytest.raises(RuntimeError, match="does not match the pinned"):
        covenant._load_source()


def test_params_derive_merchant_xonly_key() -> None:
    out = params()
    assert out.merchant_pubkey == public_key_from_secret(MERCHANT_SECRET).hex()
    assert out.model_dump() == {
        "network": "testnet-10",
        "merchant_pubkey": public_key_from_secret(MERCHANT_SECRET).hex(),
        "treasury_address": TREASURY_ADDRESS,
        "timeout_daa": 864_000,
        "min_capacity_sompi": 500_000_000,
        "max_miner_fee_sompi": 2_000_000,
        "price_sompi": PRICE,
        "close_fee_bps": 150,  # on-chain close fee of the pinned channel.sil (1.5 %, floor 0.2 KAS)
        "close_fee_floor_sompi": 20_000_000,
        "max_capacity_sompi": None,  # filled by GET /v1/channels/params from CHANNEL_BETA_MAX_CAPACITY_SOMPI
        "source_sha256": SOURCE_SHA256,
        "compiler_version": covenant.COMPILER_VERSION,
        "voucher_tag": "KasGate-Channel-Voucher-v1",
    }


@pytest.mark.parametrize(
    "address",
    [
        PrivateKey(MERCHANT_SECRET.hex()).to_public_key().to_address_ecdsa("testnet").to_string(),
        PrivateKey(MERCHANT_SECRET.hex()).to_public_key().to_address("mainnet").to_string(),
        "kaspatest:notanaddress",
        "",
    ],
    ids=["ecdsa", "mainnet", "garbage", "empty"],
)
def test_params_non_p2pk_schnorr_is_422(address: str) -> None:
    with pytest.raises(ChannelError) as err:
        channel_params(Endpoint(), address, Settings())
    assert (err.value.code, err.value.http_status) == ("payout_not_p2pk_schnorr", 422)


def test_params_p2sh_payout_is_422() -> None:
    p2sh = channel_address(params(), BUYER_PUB)
    assert p2sh.startswith("kaspatest:p")
    with pytest.raises(ChannelError) as err:
        merchant_xonly_pubkey(p2sh)
    assert (err.value.code, err.value.http_status) == ("payout_not_p2pk_schnorr", 422)


def test_params_unsupported_price_and_disabled() -> None:
    with pytest.raises(ChannelError) as err:
        channel_params(Endpoint(price_sompi=None), MERCHANT_ADDRESS, Settings())
    assert (err.value.code, err.value.http_status) == ("unsupported_price", 422)
    for settings in (Settings(channels_enabled=False), Settings(kaspa_network="kaspa:mainnet")):
        with pytest.raises(ChannelError) as err:
            channel_params(Endpoint(), MERCHANT_ADDRESS, settings)
        assert (err.value.code, err.value.http_status) == ("channels_disabled", 404)


def test_params_use_channel_price_sompi_when_set() -> None:
    params = channel_params(Endpoint(channel_price_sompi=1), MERCHANT_ADDRESS, Settings())
    assert params.price_sompi == 1
    params = channel_params(Endpoint(price_sompi=PRICE, channel_price_sompi=None), MERCHANT_ADDRESS, Settings())
    assert params.price_sompi == PRICE


def test_assert_channels_allowed() -> None:
    assert_channels_allowed(Settings())
    assert_channels_allowed(Settings(kaspa_network="kaspa:mainnet", channels_enabled=False))
    with pytest.raises(RuntimeError, match="testnet-10 only"):
        assert_channels_allowed(Settings(kaspa_network="kaspa:mainnet"))
    with pytest.raises(RuntimeError, match="KASGATE_TREASURY_ADDRESS"):
        assert_channels_allowed(Settings(kasgate_treasury_address="kaspa:qqq"))


# --- open verification (real compiler) ------------------------------------------------------------------------------


def test_expected_script_is_deterministic_and_key_bound() -> None:
    spk = expected_script_public_key(params(), BUYER_PUB)
    assert spk == expected_script_public_key(params(), BUYER_PUB)
    assert spk[:2] == b"\x00\x00" and spk[2] == 0xAA and len(spk) == 37
    assert spk != expected_script_public_key(params(), OTHER_PUB)


@pytest.mark.parametrize("as_dict", [True, False])
async def test_open_exact_script_match(as_dict: bool) -> None:
    spk = expected_script_public_key(params(), BUYER_PUB).hex()
    node = FakeNode([[utxo_entry(spk, as_dict=as_dict)]])
    verified, clock = await run_open(node)
    assert verified.covenant_id == COVENANT_ID
    assert verified.open_daa == 1_000_000
    assert verified.script_public_key == spk
    assert verified.merchant_pubkey == public_key_from_secret(MERCHANT_SECRET).hex()
    assert node.calls == [channel_address(params(), BUYER_PUB)]
    assert clock.sleeps == []


async def test_open_script_mismatch_from_other_buyer() -> None:
    wrong = expected_script_public_key(params(), OTHER_PUB).hex()
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[utxo_entry(wrong)]]))
    assert (err.value.code, err.value.http_status) == ("script_mismatch", 422)


async def test_open_script_mismatch_diagnosed_via_public_api() -> None:
    wrong = expected_script_public_key(params(), OTHER_PUB).hex()
    lookup = FakeLookup(funding=FundingOutput(script_public_key=wrong, amount_sompi=CAPACITY))
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[]]), lookup)
    assert (err.value.code, err.value.http_status) == ("script_mismatch", 422)


async def test_open_amount_mismatch_and_no_covenant_id() -> None:
    spk = expected_script_public_key(params(), BUYER_PUB).hex()
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[utxo_entry(spk, amount=CAPACITY - 1)]]))
    assert (err.value.code, err.value.http_status) == ("amount_mismatch", 422)
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[utxo_entry(spk, covenant_id=None)]]))
    assert (err.value.code, err.value.http_status) == ("no_covenant_id", 422)


async def test_open_below_min_capacity() -> None:
    with pytest.raises(ChannelError) as err:
        await run_open(FakeNode([[]]), capacity_sompi=CAPACITY - 1)
    assert (err.value.code, err.value.http_status) == ("below_min_capacity", 422)


async def test_open_waits_for_confirmation() -> None:
    spk = expected_script_public_key(params(), BUYER_PUB).hex()
    node = FakeNode([[], RpcUnavailableError("down"), [], [utxo_entry(spk)]])
    verified, clock = await run_open(node)
    assert verified.covenant_id == COVENANT_ID
    assert clock.sleeps == [2.0, 2.0, 2.0]


async def test_open_not_confirmed_within_30s_is_409() -> None:
    node = FakeNode([[]])
    with pytest.raises(ChannelError) as err:
        await run_open(node, FakeLookup(funding=None))
    assert (err.value.code, err.value.http_status) == ("not_found_retry", 409)
    assert len(node.calls) == 16


def test_open_body_is_strict() -> None:
    with pytest.raises(ValueError):
        open_body(capacity_sompi="500000000")
    with pytest.raises(ValueError):
        open_body(extra=1)
    with pytest.raises(ValueError):
        open_body(funding_txid="AB" * 32)


# --- voucher header + check -----------------------------------------------------------------------------------------


def snapshot(**overrides: Any) -> ChannelSnapshot:
    data: dict[str, Any] = {
        "covenant_id": COVENANT_ID,
        "buyer_pubkey": BUYER_PUB.hex(),
        "capacity_sompi": CAPACITY,
        "open_daa": 1_000_000,
        "timeout_daa": 864_000,
        "last_sequence": 4,
        "last_settled_sompi": 4 * PRICE,
        "status": "open",
    }
    data.update(overrides)
    return ChannelSnapshot.model_validate(data)


def signed(
    sequence: int = 5, settled: int = 5 * PRICE, secret: bytes = BUYER_SECRET, cov: str = COVENANT_ID
) -> VoucherIn:
    digest = voucher_digest(ChannelNetwork.TESTNET_10, bytes.fromhex(cov), sequence, settled)
    sig = sign_schnorr(digest, secret, bytes(32)).hex()
    return VoucherIn(covenant_id=cov, sequence=sequence, settled_sompi=settled, sig=sig)


def header(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def test_decode_voucher_header_roundtrip() -> None:
    voucher = signed()
    assert decode_voucher_header(header(voucher.model_dump())) == voucher


@pytest.mark.parametrize(
    "value",
    [
        "",
        "!!!",
        header(signed().model_dump()) + "=",
        base64.urlsafe_b64encode(json.dumps(signed().model_dump()).encode()).rstrip(b"=").decode(),
        header({**signed().model_dump(), "extra": 1}),
        header({**signed().model_dump(), "sequence": True}),
        header({**signed().model_dump(), "settled_sompi": "5000000"}),
        header({**signed().model_dump(), "sequence": 0}),
        header({**signed().model_dump(), "sig": "00"}),
        base64.urlsafe_b64encode(b"[1]").rstrip(b"=").decode(),
        "A" * 2000,
    ],
    ids=[
        "empty",
        "not-b64",
        "padded",
        "non-jcs",
        "extra",
        "bool",
        "string-int",
        "zero-seq",
        "short-sig",
        "array",
        "too-long",
    ],
)
def test_decode_voucher_header_rejects(value: str) -> None:
    with pytest.raises(ChannelError) as err:
        decode_voucher_header(value)
    assert (err.value.code, err.value.http_status) == ("bad_voucher_encoding", 402)


def test_check_voucher_accepts_next_voucher() -> None:
    accepted = check_voucher(snapshot(), signed(), PRICE, current_daa=1_000_100)
    assert (accepted.sequence, accepted.settled_sompi) == (5, 5 * PRICE)
    assert accepted.fee_at_close_sompi == 20_000_000
    assert accepted.closable is False


@pytest.mark.parametrize(
    ("snap", "voucher", "daa", "code"),
    [
        ({"status": "closed"}, {}, 1_000_100, "channel_not_open"),
        ({"status": "refunded"}, {}, 1_000_100, "channel_not_open"),
        ({}, {"cov": "ee" * 32}, 1_000_100, "covenant_mismatch"),
        ({}, {"sequence": 4}, 1_000_100, "bad_sequence"),
        ({}, {"sequence": 6, "settled": 6 * PRICE}, 1_000_100, "bad_sequence"),
        ({}, {"settled": 5 * PRICE - 1}, 1_000_100, "bad_amount"),
        ({}, {"settled": 5 * PRICE + 1}, 1_000_100, "bad_amount"),
        (
            {"capacity_sompi": 5 * PRICE + 20_000_000 + 20_000_000 + MAX_MINER_FEE_SOMPI - 1},
            {},
            1_000_100,
            "over_capacity",
        ),
        ({}, {}, 1_000_000 + 864_000 - 36_000, "too_close_to_timeout"),
        ({}, {"secret": OTHER_SECRET}, 1_000_100, "bad_signature"),
    ],
)
def test_check_voucher_rejections(snap: dict[str, Any], voucher: dict[str, Any], daa: int, code: str) -> None:
    with pytest.raises(VoucherRejected) as err:
        check_voucher(snapshot(**snap), signed(**voucher), PRICE, current_daa=daa)
    assert err.value.code == code


def test_check_voucher_capacity_and_timeout_boundaries() -> None:
    exact = 5 * PRICE + 20_000_000 + 20_000_000 + MAX_MINER_FEE_SOMPI
    check_voucher(snapshot(capacity_sompi=exact), signed(), PRICE, current_daa=1_000_000 + 864_000 - 36_001)


def test_check_voucher_rejects_tampered_amount_signature() -> None:
    good = signed()
    forged = VoucherIn(covenant_id=COVENANT_ID, sequence=5, settled_sompi=5 * PRICE, sig=signed(settled=6 * PRICE).sig)
    assert forged.sig != good.sig
    with pytest.raises(VoucherRejected) as err:
        check_voucher(snapshot(), forged, PRICE, current_daa=1_000_100)
    assert err.value.code == "bad_signature"


# --- status helpers -------------------------------------------------------------------------------------------------


def test_close_fee_closable_and_close_by() -> None:
    assert close_fee(1) == 20_000_000
    assert close_fee(1_333_333_334) == 20_000_001
    assert close_fee(2_000_000_000) == 30_000_000
    assert closable(40_000_000) and not closable(39_999_999) and not closable(0)
    now = datetime(2026, 12, 3, tzinfo=UTC)
    window = close_by(1_000_000, 864_000, 1_000_000, now=now)
    assert window.close_by_daa == 1_828_000
    assert window.refund_after_daa == 1_864_000
    assert (window.approx_close_by - now).total_seconds() == 82_800


# --- watcher --------------------------------------------------------------------------------------------------------


def test_classify_real_tn10_spends() -> None:
    assert classify_spend(SPENDS["close"]["signature_script"]) == "closed"
    assert classify_spend(SPENDS["refund"]["signature_script"]) == "refunded"
    assert classify_spend("") is None
    assert classify_spend("zz") is None
    assert classify_spend("04deadbeef01ac") is None
    assert classify_spend("ac04ecabfcc801ac") is None
    assert classify_spend("4d0500") is None


@dataclass
class FakeStore:
    channels: list[OpenChannelRef]
    marked: list[tuple[str, str, str]] = field(default_factory=list)
    already: set[str] = field(default_factory=set)

    async def list_open_channels(self) -> Sequence[OpenChannelRef]:
        return self.channels

    async def mark_channel_spent(self, covenant_id: str, status: str, close_tx_id: str) -> bool:
        if covenant_id in self.already:
            return False
        self.marked.append((covenant_id, status, close_tx_id))
        return True


def ref(n: int) -> OpenChannelRef:
    buyer = public_key_from_secret(bytes([n + 0x50]) * 32)
    return OpenChannelRef(
        covenant_id=f"{n:02x}" * 32,
        funding_tx_id=f"{n + 0x10:02x}" * 32,
        output_index=0,
        script_public_key=expected_script_public_key(params(), buyer).hex(),
        last_settled_sompi=n * PRICE,
    )


async def test_watch_once_classifies_close_vs_refund() -> None:
    live, closed, refunded, unknown, pending, raced, failing = (ref(i) for i in range(1, 8))
    node = FakeNode(
        by_address={
            channel_address_of(live): [
                {**utxo_entry(live.script_public_key), "outpoint": {"transactionId": live.funding_tx_id, "index": 0}}
            ]
        }
    )
    lookup = FakeLookup(
        spends={
            closed.funding_tx_id: SpendingTx(tx_id="c1" * 32, signature_script=SPENDS["close"]["signature_script"]),
            refunded.funding_tx_id: SpendingTx(tx_id="r1" * 32, signature_script=SPENDS["refund"]["signature_script"]),
            unknown.funding_tx_id: SpendingTx(tx_id="u1" * 32, signature_script="51"),
            raced.funding_tx_id: SpendingTx(tx_id="d1" * 32, signature_script=SPENDS["close"]["signature_script"]),
            failing.funding_tx_id: httpx.ConnectError("down"),
        }
    )
    store = FakeStore([live, closed, refunded, unknown, pending, raced, failing], already={raced.covenant_id})
    events: list[tuple[str, dict[str, Any]]] = []

    async def hook(event: str, data: Mapping[str, Any]) -> None:
        events.append((event, dict(data)))

    assert await watch_once(node, lookup, store, hook) == 2
    assert store.marked == [
        (closed.covenant_id, "closed", "c1" * 32),
        (refunded.covenant_id, "refunded", "r1" * 32),
    ]
    assert events == [
        (
            "channel.closed",
            {"channel_id": closed.covenant_id, "close_tx_id": "c1" * 32, "last_settled_sompi": 2 * PRICE},
        ),
        ("channel.refunded", {"channel_id": refunded.covenant_id, "close_tx_id": "r1" * 32}),
    ]


def channel_address_of(channel: OpenChannelRef) -> str:
    return _address(channel.script_public_key)


async def test_watch_once_skips_pass_when_node_down() -> None:
    store = FakeStore([ref(1)])

    async def hook(event: str, data: Mapping[str, Any]) -> None:
        raise AssertionError("no events expected")

    assert await watch_once(FakeNode([RpcUnavailableError("down")]), FakeLookup(), store, hook) == 0
    assert store.marked == []


async def test_run_channel_watcher_loops_until_cancelled() -> None:
    calls = 0
    third_pass = asyncio.Event()

    class CountingStore(FakeStore):
        async def list_open_channels(self) -> Sequence[OpenChannelRef]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("transient")
            if calls == 3:
                third_pass.set()
            return []

    async def hook(event: str, data: Mapping[str, Any]) -> None:
        return None

    task = asyncio.create_task(run_channel_watcher(FakeNode([[]]), FakeLookup(), CountingStore([]), hook, interval=0))
    await asyncio.wait_for(third_pass.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls >= 3


# --- public REST lookup ---------------------------------------------------------------------------------------------


async def test_public_api_lookup_parsing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/transactions/{FUNDING_TXID}":
            return httpx.Response(
                200,
                json={
                    "is_accepted": True,
                    "outputs": [{"index": 0, "amount": CAPACITY, "script_public_key": "AA20" + "00" * 32 + "87"}],
                },
            )
        if request.url.path == "/transactions/" + "ff" * 32:
            return httpx.Response(404, json={"detail": "not found"})
        if request.url.path.endswith("/full-transactions"):
            assert request.url.params["resolve_previous_outpoints"] == "no"
            return httpx.Response(
                200,
                json=[
                    {"transaction_id": "99" * 32, "is_accepted": False, "inputs": []},
                    {
                        "transaction_id": SPENDS["close"]["tx_id"],
                        "is_accepted": True,
                        "inputs": [
                            {
                                "previous_outpoint_hash": FUNDING_TXID,
                                "previous_outpoint_index": "0",
                                "signature_script": SPENDS["close"]["signature_script"],
                            }
                        ],
                    },
                ],
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        lookup = PublicApiLookup(client, "https://api.test")
        funding = await lookup.funding_output(FUNDING_TXID, 0)
        assert funding == FundingOutput(script_public_key="0000aa20" + "00" * 32 + "87", amount_sompi=CAPACITY)
        assert await lookup.funding_output(FUNDING_TXID, 1) is None
        assert await lookup.funding_output("ff" * 32, 0) is None
        spend = await lookup.spending_tx("kaspatest:p", FUNDING_TXID, 0)
        assert spend is not None and spend.tx_id == SPENDS["close"]["tx_id"]
        assert await lookup.spending_tx("kaspatest:p", FUNDING_TXID, 1) is None
