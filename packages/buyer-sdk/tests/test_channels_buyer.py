"""Buyer side: open, voucher payments (monotonic, concurrent, crash-safe), capacity/spend caps, refund, guards."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import kaspa
import pytest
from channels_support import (
    BUYER_ADDRESS,
    BUYER_KEY,
    BUYER_PUB,
    CAPACITY,
    PRICE,
    SLUG,
    FakeChain,
    FakeGateway,
)

import kasgate_client.channel_protocol as cp
from kasgate_client import (
    ChannelBuyer,
    ChannelCapacityError,
    ChannelExpiringError,
    ChannelNetworkError,
    ChannelProtocolError,
    ChannelRefundNotAvailableError,
    ChannelStateError,
    ChannelTransactionError,
    ChannelVoucherRejectedError,
    ConfigurationError,
    InsufficientFundsError,
    decode_voucher_header,
)
from kasgate_client.channel_state import ChannelStateStore

URL = "/v1/proxy/demo/echo"


class Env:
    def __init__(
        self, tmp_path: Path, price: int = PRICE, **buyer_kwargs: object
    ) -> None:
        self.chain = FakeChain()
        self.chain.fund_wallet()
        self.gw = FakeGateway(self.chain, price)
        self.state_dir = tmp_path / "state"
        self.kwargs = buyer_kwargs
        self.buyer = self.make()

    def make(self, **override: object) -> ChannelBuyer:
        kwargs: dict[str, object] = {
            "state_dir": self.state_dir,
            "chain": self.chain,
            "http_client": self.gw.client(),
            **self.kwargs,
            **override,
        }
        return ChannelBuyer(BUYER_KEY, "http://gw.test", **kwargs)  # type: ignore[arg-type]


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


async def open_channel(env: Env, capacity: int = CAPACITY) -> str:
    record = await env.buyer.open(SLUG, capacity)
    return record.covenant_id


# ------------------------------------------------------------------------------------------- open


async def test_open_compiles_funds_a_covenant_and_registers(env: Env) -> None:
    record = await env.buyer.open(SLUG, CAPACITY)
    assert (
        record.status == "open"
        and record.slug == SLUG
        and record.capacity_sompi == CAPACITY
    )
    assert (
        record.buyer_pubkey == BUYER_PUB
        and record.price_sompi == PRICE
        and record.open_daa == env.chain.daa
    )
    (tx,) = env.chain.submitted
    data = tx.to_dict()
    expected_spk = cp.expected_script_public_key(record.params, BUYER_PUB)
    out0 = data["outputs"][0]
    assert out0["value"] == CAPACITY
    assert (
        int(out0["scriptPublicKey"]["version"]).to_bytes(2, "big")
        + bytes.fromhex(out0["scriptPublicKey"]["script"])
        == expected_spk
    )
    assert (
        out0["covenant"]["covenantId"] == record.covenant_id
        and out0["covenant"]["authorizingInput"] == 0
    )
    change = data["outputs"][1]
    assert change["value"] > 90_000_000_000  # change back to the wallet
    assert (
        change["scriptPublicKey"]["script"]
        == kaspa.pay_to_address_script(kaspa.Address(BUYER_ADDRESS)).script
    )
    assert record.funding_txid == str(tx.id) and record.output_index == 0
    assert env.gw.channels[record.covenant_id]["capacity_sompi"] == CAPACITY
    assert env.buyer.state(record.covenant_id) == record  # persisted
    # the only requests: params (GET) then registration (POST)
    assert [(r.method, r.url.path) for r in env.gw.requests] == [
        ("GET", "/v1/channels/params"),
        ("POST", "/v1/channels"),
    ]


async def test_register_treats_channel_exists_as_idempotent_success(env: Env) -> None:
    original = env.gw._open

    async def already_exists(request: httpx.Request) -> httpx.Response:
        await original(request)
        return httpx.Response(
            409,
            json={
                "error": "channel_exists",
                "message": "already registered",
                "slug": SLUG,  # the recorded channel's slug and price, as the signed-open gateway reports them
                "price_sompi": PRICE,
            },
        )

    env.gw._open = already_exists  # type: ignore[method-assign]
    record = await env.buyer.open(SLUG, CAPACITY)
    assert record.status == "open" and record.covenant_id in env.gw.channels
    assert env.buyer.state(record.covenant_id).status == "open"


async def test_open_refuses_params_that_differ_from_the_pinned_contract(
    env: Env,
) -> None:
    env.gw.params_override = {"source_sha256": "0" * 64}
    with pytest.raises(ChannelProtocolError):
        await env.buyer.open(SLUG, CAPACITY)
    assert env.chain.submitted == []  # nothing was funded
    env.gw.params_override = {"compiler_version": "silverc 9"}
    with pytest.raises(ChannelProtocolError):
        await env.buyer.open(SLUG, CAPACITY)
    assert env.chain.submitted == []


async def test_open_refuses_bad_capacity_price_cap_and_poor_wallet(
    tmp_path: Path,
) -> None:
    env = Env(tmp_path)
    with pytest.raises(ConfigurationError):
        await env.buyer.open(SLUG, 499_999_999)  # below min_capacity_sompi
    capped = Env(tmp_path / "capped", max_spend_per_call_kas=0.5)  # price is 0.6 KAS
    with pytest.raises(ChannelCapacityError):
        await capped.buyer.open(SLUG, CAPACITY)
    assert capped.chain.submitted == []
    poor = Env(tmp_path / "poor")
    poor.chain.utxo_sets.clear()
    with pytest.raises(InsufficientFundsError):
        await poor.buyer.open(SLUG, CAPACITY)
    assert poor.chain.submitted == []


async def test_open_refuses_a_funding_tx_with_an_all_zero_covenant_id(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The covenant rejects a zero covenant id on close (channel.sil), so such a channel must never be funded."""
    import dataclasses

    from kasgate_client import channel_buyer

    real = channel_buyer.build_funding_tx

    class ZeroCovenantTx:
        def __init__(self, tx: object) -> None:
            self._tx = tx

        def to_dict(self) -> dict[str, object]:
            data = self._tx.to_dict()  # type: ignore[attr-defined]
            outputs = [dict(o) for o in data["outputs"]]
            outputs[0]["covenant"] = {"authorizingInput": 0, "covenantId": "00" * 32}
            return {**data, "outputs": outputs}

        def __getattr__(self, name: str) -> object:
            return getattr(self._tx, name)

    def patched(*args: object, **kwargs: object) -> object:
        plan = real(*args, **kwargs)  # type: ignore[arg-type]
        return dataclasses.replace(plan, tx=ZeroCovenantTx(plan.tx))

    monkeypatch.setattr(channel_buyer, "build_funding_tx", patched)
    with pytest.raises(ChannelTransactionError, match="all-zero"):
        await env.buyer.open(SLUG, CAPACITY)
    assert env.chain.submitted == []  # nothing was broadcast


async def test_open_is_write_ahead_persisted_before_broadcast(env: Env) -> None:
    env.chain.fail_submit = True
    with pytest.raises(RuntimeError):
        await env.buyer.open(SLUG, CAPACITY)
    (cid,) = ChannelStateStore(env.state_dir).list_ids()
    assert (
        env.buyer.state(cid).status == "funded"
    )  # refund stays possible even after a crash here


async def test_open_rejects_a_gateway_channel_id_that_differs_from_the_covenant(
    env: Env,
) -> None:
    env.gw.channel_id_override = "ab" * 32
    with pytest.raises(ChannelProtocolError, match="channel_id"):
        await env.buyer.open(SLUG, CAPACITY)


async def test_open_surfaces_gateway_rejection_and_keeps_the_funded_record(
    env: Env,
) -> None:
    env.gw.params = env.gw.params.model_copy(update={"merchant_pubkey": "ab" * 32})
    # the gateway now serves another merchant key than the one the SDK sent: 422 merchant_pubkey_mismatch (the open
    # request names the key of the params the channel was compiled with; main's gateway checks it before the script)
    original = env.gw._open

    async def other_script(request: httpx.Request) -> httpx.Response:
        env.gw.params = env.gw.params.model_copy(update={"merchant_pubkey": "cd" * 32})
        return await original(request)

    env.gw._open = other_script  # type: ignore[method-assign]
    with pytest.raises(ChannelProtocolError, match="merchant_pubkey_mismatch"):
        await env.buyer.open(SLUG, CAPACITY)
    (cid,) = ChannelStateStore(env.state_dir).list_ids()
    assert env.buyer.state(cid).status == "funded"


async def test_failed_script_comparison_stops_before_registering(env: Env) -> None:
    class Tampered(FakeChain):
        async def submit(self, tx: object) -> str:
            txid = await super().submit(tx)
            for items in self.utxo_sets.values():
                for item in items:
                    if (
                        item["outpoint"]["transactionId"] == txid
                        and item["utxoEntry"]["covenantId"]
                    ):
                        item["utxoEntry"]["scriptPublicKey"]["script"] = (
                            "aa20" + "00" * 32 + "87"
                        )
            return txid

    env.chain.__class__ = Tampered
    with pytest.raises(ChannelProtocolError):
        await env.buyer.open(SLUG, CAPACITY)
    assert [r.url.path for r in env.gw.requests] == [
        "/v1/channels/params"
    ]  # never POSTed


# ------------------------------------------------------------------------------------------- pay


async def test_pay_signs_consecutive_vouchers_the_gateway_accepts(env: Env) -> None:
    cid = await open_channel(env)
    for n in range(1, 4):
        response = await env.buyer.call(cid, "GET", URL)
        assert response.status_code == 200
        header = env.gw.requests[-1].headers["X-KasGate-Channel-Voucher"]
        voucher = decode_voucher_header(header)
        assert (voucher.sequence, voucher.settled_sompi) == (n, n * PRICE)
    assert env.gw.committed == [(1, PRICE), (2, 2 * PRICE), (3, 3 * PRICE)]
    state = env.buyer.state(cid)
    assert (state.last_sequence, state.last_settled_sompi, state.pending) == (
        3,
        3 * PRICE,
        None,
    )


async def test_concurrent_calls_get_unique_monotonic_vouchers_and_never_overpay(
    env: Env,
) -> None:
    cid = await open_channel(env)
    results = await asyncio.gather(*(env.buyer.call(cid, "GET", URL) for _ in range(6)))
    assert all(r.status_code == 200 for r in results)
    assert env.gw.committed == [
        (n, n * PRICE) for n in range(1, 7)
    ]  # exactly 1..6, in order, each +price
    sent = [
        decode_voucher_header(r.headers["X-KasGate-Channel-Voucher"]).sequence
        for r in env.gw.requests
        if "voucher" in r.url.path or r.url.path == URL
    ]
    assert sorted(sent) == list(range(1, 7)) and len(set(sent)) == 6
    state = env.buyer.state(cid)
    assert state.last_sequence == 6 and state.last_settled_sompi == 6 * PRICE
    assert env.gw.channels[cid]["last_settled_sompi"] == 6 * PRICE


async def test_state_persists_across_restarts_and_one_process_owns_the_state(
    env: Env,
) -> None:
    cid = await open_channel(env)
    await env.buyer.call(cid, "GET", URL)
    with pytest.raises(ChannelStateError, match="in use"):
        env.make()  # second owner of the same state directory
    await env.buyer.aclose()
    again = env.make()
    await again.call(cid, "GET", URL)
    assert env.gw.committed == [(1, PRICE), (2, 2 * PRICE)]
    assert oct(next(env.state_dir.glob("*.json")).stat().st_mode & 0o777) == "0o600"


async def test_capacity_is_enforced_before_signing(env: Env) -> None:
    cid = await open_channel(
        env
    )  # 5 KAS, 0.6 KAS per call: 7 calls fit (7 * 0.6 + 0.2 fee + 0.22 reserve <= 5)
    for _ in range(7):
        await env.buyer.call(cid, "GET", URL)
    seen = len(env.gw.requests)
    with pytest.raises(ChannelCapacityError):
        await env.buyer.call(cid, "GET", URL)
    assert len(env.gw.requests) == seen  # nothing was signed or sent for the 8th
    state = env.buyer.state(cid)
    assert state.last_sequence == 7 and state.pending is None
    assert (
        state.last_settled_sompi
        + cp.close_fee(state.last_settled_sompi)
        + 20_000_000
        + 2_000_000
        <= CAPACITY
    )


async def test_per_call_spend_cap_is_enforced_before_signing(env: Env) -> None:
    cid = await open_channel(env)
    await env.buyer.aclose()
    capped = env.make(max_spend_per_call_kas=0.5)
    seen = len(env.gw.requests)
    with pytest.raises(ChannelCapacityError, match="max_spend_per_call_kas"):
        await capped.call(cid, "GET", URL)
    assert len(env.gw.requests) == seen
    assert capped.state(cid).last_sequence == 0


async def test_unanswered_attempt_is_resent_not_skipped_when_the_gateway_committed_it(
    env: Env,
) -> None:
    cid = await open_channel(env)
    env.gw.drop_response_once = (
        True  # gateway commits voucher 1, the client sees a timeout
    )
    with pytest.raises(httpx.ReadTimeout):
        await env.buyer.call(cid, "GET", URL)
    state = env.buyer.state(cid)
    assert (
        state.pending is not None
        and state.pending.ambiguous
        and state.pending.sequence == 1
    )
    response = await env.buyer.call(
        cid, "GET", URL
    )  # resend of 1 -> bad_sequence -> advance, pay with 2
    assert response.status_code == 200
    assert env.gw.committed == [
        (1, PRICE),
        (2, 2 * PRICE),
    ]  # one extra call paid for, nothing double-spent
    final = env.buyer.state(cid)
    assert (final.last_sequence, final.last_settled_sompi, final.pending) == (
        2,
        2 * PRICE,
        None,
    )


async def test_unanswered_attempt_is_resent_when_the_gateway_never_saw_it(
    env: Env,
) -> None:
    cid = await open_channel(env)
    env.gw.drop_request_once = True
    with pytest.raises(httpx.ReadTimeout):
        await env.buyer.call(cid, "GET", URL)
    await env.buyer.call(
        cid, "GET", URL
    )  # the same voucher 1 is accepted: exactly one call paid
    assert env.gw.committed == [(1, PRICE)]
    assert env.buyer.state(cid).last_settled_sompi == PRICE


async def test_a_pending_voucher_survives_a_crash(env: Env) -> None:
    cid = await open_channel(env)
    env.gw.drop_response_once = True
    with pytest.raises(httpx.ReadTimeout):
        await env.buyer.call(cid, "GET", URL)
    await env.buyer.aclose()  # "crash": a new process loads the state
    again = env.make()
    await again.call(cid, "GET", URL)
    assert env.gw.committed == [(1, PRICE), (2, 2 * PRICE)]


async def test_gateway_rejection_is_raised_and_the_sequence_is_not_burned(
    env: Env,
) -> None:
    cid = await open_channel(env)
    await env.buyer.call(cid, "GET", URL)
    env.gw.status = "closed"
    with pytest.raises(ChannelVoucherRejectedError) as info:
        await env.buyer.call(cid, "GET", URL)
    assert info.value.code == "channel_not_open" and info.value.status_code == 402
    state = env.buyer.state(cid)
    assert (state.last_sequence, state.pending) == (1, None)
    env.gw.status = "open"
    await env.buyer.call(cid, "GET", URL)  # re-signs sequence 2 with the same amount
    assert env.gw.committed == [(1, PRICE), (2, 2 * PRICE)]


@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_expiring_channel_is_refused_before_signing(env: Env, delta: int) -> None:
    cid = await open_channel(env)
    await env.buyer.call(cid, "GET", URL)
    record = env.buyer.state(cid)
    cutoff = record.open_daa + record.params.timeout_daa - 36_000
    env.chain.daa = cutoff + delta
    before = env.buyer.state(cid)
    seen = len(env.gw.requests)
    if delta < 0:
        await env.buyer.call(cid, "GET", URL)  # cutoff - 1 is still allowed
        assert env.buyer.state(cid).last_sequence == 2
        return
    with pytest.raises(ChannelExpiringError):
        await env.buyer.call(cid, "GET", URL)
    assert len(env.gw.requests) == seen  # nothing sent
    assert (
        env.buyer.state(cid) == before
    )  # sequence unchanged, nothing persisted, no pending voucher
    assert before.last_sequence == 1 and before.pending is None


async def test_expiring_channel_also_blocks_a_pending_resend(env: Env) -> None:
    cid = await open_channel(env)
    env.gw.drop_response_once = True
    with pytest.raises(httpx.ReadTimeout):
        await env.buyer.call(cid, "GET", URL)
    record = env.buyer.state(cid)
    env.chain.daa = record.open_daa + record.params.timeout_daa - 36_000
    with pytest.raises(ChannelExpiringError):
        await env.buyer.call(cid, "GET", URL)
    assert env.buyer.state(cid) == record


async def test_state_disagreement_is_reported_not_papered_over(env: Env) -> None:
    cid = await open_channel(env)
    env.gw.channels[cid]["last_sequence"] = 5  # gateway is ahead of the local state
    env.gw.channels[cid]["last_settled_sompi"] = 5 * PRICE
    with pytest.raises(ChannelStateError, match="different sequence"):
        await env.buyer.call(cid, "GET", URL)
    state = env.buyer.state(cid)
    assert (
        state.last_sequence == 0
        and state.pending is not None
        and not state.pending.ambiguous
    )


async def test_upstream_errors_still_consume_the_voucher(env: Env) -> None:
    cid = await open_channel(env)
    original = env.gw._paid

    async def upstream_down(request: httpx.Request) -> httpx.Response:
        response = await original(request)
        return (
            httpx.Response(502, json={"error": "upstream_error"})
            if response.status_code == 200
            else response
        )

    env.gw._paid = upstream_down  # type: ignore[method-assign]
    response = await env.buyer.call(cid, "GET", URL)
    assert response.status_code == 502
    assert (
        env.buyer.state(cid).last_sequence == 1
    )  # committed on the gateway: no rollback, so no reuse


async def test_call_refuses_other_payment_headers_and_unknown_channels(
    env: Env,
) -> None:
    cid = await open_channel(env)
    with pytest.raises(ConfigurationError):
        await env.buyer.call(cid, "GET", URL, headers={"PAYMENT-SIGNATURE": "x"})
    with pytest.raises(ConfigurationError):
        await env.buyer.call(
            cid, "GET", URL, headers={"x-kasgate-channel-voucher": "x"}
        )
    with pytest.raises(ChannelStateError):
        await env.buyer.call("ab" * 32, "GET", URL)
    assert env.buyer.state(cid).last_sequence == 0


# ------------------------------------------------------------------------------------------- refund


async def test_refund_only_after_the_timeout_and_pays_the_buyer(env: Env) -> None:
    cid = await open_channel(env)
    await env.buyer.call(cid, "GET", URL)
    record = env.buyer.state(cid)
    timeout = record.params.timeout_daa
    submitted = len(env.chain.submitted)
    for age in (0, timeout - 1):
        env.chain.daa = record.open_daa + age
        with pytest.raises(ChannelRefundNotAvailableError):
            await env.buyer.refund(cid)
    assert (
        len(env.chain.submitted) == submitted
    )  # no transaction was even built, let alone sent
    env.chain.daa = record.open_daa + timeout  # contract: ageDaa >= timeout
    txid = await env.buyer.refund(cid)
    tx = env.chain.submitted[-1]
    assert txid == str(tx.id)
    data = tx.to_dict()
    assert (
        len(data["inputs"]) == 1 and data["inputs"][0]["sequence"] == timeout
    )  # relative lock the script checks
    assert data["inputs"][0]["previousOutpoint"]["transactionId"] == record.funding_txid
    (out,) = data["outputs"]
    assert (
        out["scriptPublicKey"]["script"]
        == kaspa.pay_to_address_script(kaspa.Address(BUYER_ADDRESS)).script
    )
    assert (
        CAPACITY - 2_000_000 < out["value"] < CAPACITY
    )  # fee >= the 100 sompi/gram relay floor, <= the cap
    sigscript = bytes.fromhex(data["inputs"][0]["signatureScript"])
    assert (
        cp.REFUND_DISPATCH_TAG in sigscript
        and cp.redeem_script(record.params, BUYER_PUB) in sigscript
    )
    assert env.buyer.state(cid).status == "refunded"
    with pytest.raises(ChannelStateError):
        await env.buyer.call(
            cid, "GET", URL
        )  # no voucher is ever signed for a refunded channel
    with pytest.raises(ChannelStateError):
        await env.buyer.refund(cid)


async def test_refund_fee_cap_and_missing_utxo(env: Env) -> None:
    cid = await open_channel(env)
    record = env.buyer.state(cid)
    env.chain.daa = record.open_daa + record.params.timeout_daa
    env.chain.rate = 10_000_000
    env.buyer.max_network_fee_sompi = (
        1_000  # even the minimum relay rate cannot fit this cap
    )
    with pytest.raises(ChannelTransactionError, match="fee cap"):
        await env.buyer.refund(cid)
    env.buyer.max_network_fee_sompi = 5_000_000
    await env.buyer.refund(
        cid
    )  # a huge estimate is clamped under the cap instead of refused
    assert 0 < env.buyer.last_refund.fee_sompi <= 5_000_000  # type: ignore[union-attr]
    env.buyer._store.save(env.buyer.state(cid).model_copy(update={"status": "open"}))
    env.chain.rate = 1
    env.chain.utxo_sets[cp.channel_address(record.params, BUYER_PUB)].clear()
    with pytest.raises(ChannelStateError, match="not found"):
        await env.buyer.refund(cid)


# ------------------------------------------------------------------------------------------- guards


async def test_mainnet_is_refused_unless_explicitly_allowed(tmp_path: Path) -> None:
    refused = tmp_path / "refused"
    for name in ("mainnet", "kaspa:mainnet"):
        with pytest.raises(ChannelNetworkError, match="refused.*opt-in"):
            ChannelBuyer(BUYER_KEY, "http://gw.test", network=name, state_dir=refused)
    assert not refused.exists()  # refused before any state was touched
    async with ChannelBuyer(
        BUYER_KEY,
        "http://gw.test",
        network="kaspa:mainnet",
        allow_mainnet=True,
        state_dir=tmp_path / "mainnet",
    ) as buyer:
        assert buyer.network == "mainnet"
        assert buyer.address.startswith("kaspa:q")


def test_bad_arguments(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        ChannelBuyer(
            BUYER_KEY, "http://gw.test", max_spend_per_call_kas=0, state_dir=tmp_path
        )
    with pytest.raises(ChannelProtocolError):
        ChannelBuyer("nothex", "http://gw.test", state_dir=tmp_path)


# ------------------------------------------------------------------------------- funding txid regression

# Real TN10 funding tx c5310dd4…a66d (covenant 83ae7d7b…2731): its id covers the covenant binding, which the
# kaspa SDK's cached `Transaction.id` did NOT (it stayed c8d8e629…1265 after `populate_genesis_covenants`).
REAL_FUNDING_ID = "c5310dd425013a424b1c55380c991f7db17c47db54af1319f0f2d5a80cbba66d"
STALE_ID = "c8d8e629fd6f11009a442a6c2a0281a116fe92e54102b002b847b803993f1265"
REAL_COVENANT = "83ae7d7bda0936315d90b21ff1e53ef09e7e5f4c7070862c1df00b9ba24e2731"


def _real_funding_tx() -> kaspa.Transaction:
    from kasgate_client import channel_chain as cc

    wallet_script = (
        "20ae10faeccb80e4777d9d2bf87a2d4e277f4ec8fc9adba8ca35b1b7ffa5de1331ac"
    )
    wallet_spk = kaspa.ScriptPublicKey(0, wallet_script)
    channel_spk = kaspa.ScriptPublicKey(
        0, "aa208399337dd00bc9d4037244aeca8553073d82ab5c076389c84eac0e4930b488b987"
    )
    coin = {
        "address": "kaspatest:qzhpp7hvewqwgaman54ls73dfcnh7nkgljddh2x2xkcm0la9mcfnzff8ptm55",
        "outpoint": {
            "transactionId": "b15247f0d158488ae844c6a37bf1b5522d4731933a800ce402d533aa948a3b06",
            "index": 2,
        },
        "utxoEntry": {
            "amount": 692_357_211_000,
            "scriptPublicKey": {"version": 0, "script": wallet_script},
            "blockDaaScore": 1,
            "isCoinbase": False,
        },
    }
    tx = cc._tx(
        [cc._input(coin, budget=10)],
        [(channel_spk, 500_000_000), (wallet_spk, 691_856_291_000)],
        2083,
    )
    tx.populate_genesis_covenants(
        [kaspa.GenesisCovenantGroup(authorizing_input=0, outputs=[0])]
    )
    return tx


def test_real_tn10_funding_tx_id_includes_the_covenant_binding() -> None:
    tx = _real_funding_tx()
    assert tx.to_dict()["outputs"][0]["covenant"]["covenantId"] == REAL_COVENANT
    assert str(tx.id) == STALE_ID  # the SDK's cached id is stale: the bug
    assert str(tx.finalize()) == REAL_FUNDING_ID  # the on-chain id
    assert str(tx.id) == REAL_FUNDING_ID


async def test_funding_plan_id_equals_the_id_the_node_assigns(env: Env) -> None:
    from channels_support import entry

    from kasgate_client.channel_chain import build_funding_tx

    params = cp.ChannelParams.model_validate(
        __import__("channels_support").gateway_params().model_dump(mode="json")
    )
    spk = kaspa.pay_to_address_script(kaspa.Address(BUYER_ADDRESS))
    coin = entry("aa" * 32, 0, 1_000_00000000, BUYER_ADDRESS, spk)
    plan = build_funding_tx(
        [coin],
        kaspa.PrivateKey(BUYER_KEY),
        BUYER_ADDRESS,
        cp.redeem_script(params, BUYER_PUB),
        CAPACITY,
        1,
    )
    node_id = str(kaspa.Transaction.from_dict(plan.tx.to_dict()).finalize())
    assert plan.tx_id == node_id == str(plan.tx.id)
    stale = str(
        kaspa.Transaction.from_dict(
            {
                **plan.tx.to_dict(),
                "outputs": [
                    {**o, "covenant": None} for o in plan.tx.to_dict()["outputs"]
                ],
            }
        ).finalize()
    )
    assert stale != plan.tx_id  # the covenant binding really is part of the id


async def test_open_with_a_node_id_mismatch_keeps_the_real_outpoint_and_recovers(
    env: Env,
) -> None:
    real_submit = env.chain.submit

    async def lying_submit(tx: object) -> str:
        await real_submit(tx)
        return "ee" * 32  # a node id that differs from what was signed

    env.chain.submit = lying_submit  # type: ignore[method-assign]
    with pytest.raises(ChannelTransactionError, match="kasgate-channel register"):
        await env.buyer.open(SLUG, CAPACITY)
    (cid,) = env.buyer._store.list_ids()
    assert env.buyer.state(cid).funding_txid == "ee" * 32
    assert env.gw.channels == {}  # never registered

    # recovery: the funding output is found by its covenant id and the record repaired, then registered
    env.chain.submit = real_submit  # type: ignore[method-assign]
    record = await env.buyer.register(cid)
    on_chain = str(
        env.chain.submitted[0].to_dict()
        and kaspa.Transaction.from_dict(env.chain.submitted[0].to_dict()).finalize()
    )
    assert record.status == "open" and record.funding_txid == on_chain
    assert record.output_index == 0 and record.open_daa == env.chain.daa
    assert cid in env.gw.channels
    # the repaired channel pays...
    resp = await env.buyer.call(cid, "GET", URL)
    assert resp.status_code == 200
    # ...and refunds after the timeout, spending the real outpoint
    env.chain.daa = record.open_daa + record.params.timeout_daa
    await env.buyer.refund(cid)
    data = env.chain.submitted[-1].to_dict()
    assert data["inputs"][0]["previousOutpoint"]["transactionId"] == on_chain
    assert env.buyer.state(cid).status == "refunded"


async def test_register_repairs_a_wrong_local_txid_and_checks_the_chain(
    env: Env,
) -> None:
    cid = await open_channel(env)
    rec = env.buyer.state(cid)
    good = rec.funding_txid
    env.buyer._store.save(
        rec.model_copy(update={"funding_txid": "c8" * 32, "status": "funded"})
    )
    env.gw.channels.clear()
    with pytest.raises(ChannelStateError):
        await env.buyer.register(cid, "c8" * 32)  # an id that is not on-chain
    fixed = await env.buyer.register(cid, good)
    assert (
        fixed.funding_txid == good and fixed.status == "open" and cid in env.gw.channels
    )
    with pytest.raises(ChannelStateError):
        await env.buyer.register("00" * 32)


def test_cli_register_and_refund_require_the_buyer_key_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kasgate_client.channel_cli import main

    monkeypatch.delenv("KASGATE_BUYER_KEY_FILE", raising=False)
    for command in ("register", "refund"):
        assert (
            main([command, "--channel-id", "ab" * 32, "--network", "testnet-10"]) == 2
        )
    assert (
        main(
            [
                "register",
                "--channel-id",
                "ab" * 32,
                "--network",
                "testnet-10",
                "--funding-txid",
                "zz",
            ]
        )
        == 2
    )


async def test_refund_finds_a_channel_recorded_with_the_old_stale_funding_txid(
    env: Env,
) -> None:
    cid = await open_channel(env)
    record = env.buyer.state(cid)
    env.buyer._store.save(record.model_copy(update={"funding_txid": "c8" * 32}))
    env.chain.daa = record.open_daa + record.params.timeout_daa
    await env.buyer.refund(cid)
    data = env.chain.submitted[-1].to_dict()
    assert data["inputs"][0]["previousOutpoint"]["transactionId"] == record.funding_txid
    assert env.buyer.state(cid).funding_txid == record.funding_txid


async def test_funding_and_refund_fees_follow_the_clamped_rate(env: Env) -> None:
    env.chain.rate = 100
    cid = await open_channel(env)
    funding = env.chain.submitted[0].to_dict()
    paid = 1_000_00000000 - sum(o["value"] for o in funding["outputs"])
    assert 0 < paid <= 5_000_000
    record = env.buyer.state(cid)
    env.chain.daa = record.open_daa + record.params.timeout_daa
    env.chain.rate = 10_000_000
    await env.buyer.refund(cid)
    plan = env.buyer.last_refund
    assert plan is not None and 1 <= plan.feerate < 10_000_000
    assert plan.fee_sompi <= 5_000_000


async def test_refund_fallback_checks_the_script_and_amount_like_register(
    env: Env,
) -> None:
    cid = await open_channel(env)
    record = env.buyer.state(cid)
    env.buyer._store.save(record.model_copy(update={"funding_txid": "c8" * 32}))
    env.chain.daa = record.open_daa + record.params.timeout_daa
    env.buyer._store.save(
        env.buyer.state(cid).model_copy(update={"capacity_sompi": CAPACITY + 1})
    )
    with pytest.raises(ChannelProtocolError, match="amount"):
        await env.buyer.refund(cid)
    assert env.buyer.state(cid).status == "open"  # nothing was refunded


def test_funding_prices_the_signed_size_with_16_inputs() -> None:
    from channels_support import entry

    from kasgate_client import channel_chain as cc

    params = cp.ChannelParams.model_validate(
        __import__("channels_support").gateway_params().model_dump(mode="json")
    )
    spk = kaspa.pay_to_address_script(kaspa.Address(BUYER_ADDRESS))
    coins = [
        entry(f"{i + 1:02x}" * 32, 0, 35_000_000, BUYER_ADDRESS, spk) for i in range(16)
    ]
    plan = cc.build_funding_tx(
        coins,
        kaspa.PrivateKey(BUYER_KEY),
        BUYER_ADDRESS,
        cp.redeem_script(params, BUYER_PUB),
        500_000_000,
        1,
    )
    assert len(plan.tx.to_dict()["inputs"]) == 16
    signed = cc.relay_mass(
        plan.tx
    )  # measured on the signed transaction (66-byte sig scripts)
    assert plan.fee_sompi >= cc.MIN_RELAY_FEERATE * signed
    unsigned = cc._tx([cc._input(c) for c in coins], [(spk, 500_000_000), (spk, 1)], 0)
    assert (
        cc.relay_mass(unsigned) < signed - 500
    )  # the unsigned size would have underpaid
    assert plan.fee_sompi <= 5_000_000
