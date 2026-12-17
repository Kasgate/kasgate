"""Chain access and transaction builders for kasgate-channels-v1 (testnet-10; mainnet opt-in): fund, close, refund.

Mirrors the transactions that were accepted on TN10 by the research harness: the funding transaction binds output 0
to a new covenant (genesis group authorized by input 0), a close/refund spends the channel UTXO with the covenant's
signature script (`build_sig_script(entry, args)` followed by the pushed redeem script) at compute budget 60, and the
fee is `(mass + 100 * budget + 200) * feerate` with the feerate CLAMPED so the fee never exceeds the cap (see
`clamp_feerate`). Nothing here talks to the gateway.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any, Final, Protocol

import kaspa

from .channel_protocol import (
    MAX_MINER_FEE_SOMPI,
    MIN_OUTPUT_SOMPI,
    ChannelParams,
    ChannelRead,
    Voucher,
    closable,
    close_fee,
    close_fee_bps_of,
    compile_channel,
    p2pk_spk,
    p2sh_spk_object,
    xonly_pubkey_hex,
)
from .constants import DEFAULT_MAX_NETWORK_FEE_SOMPI, DEFAULT_MIN_CHANGE_SOMPI
from .exceptions import (
    ChannelNotClosableError,
    ChannelProtocolError,
    ChannelTransactionError,
    InsufficientFundsError,
    RpcError,
)

logger = logging.getLogger(__name__)
NETWORK_ID: Final = "testnet-10"
SUBNETWORK_ID: Final = bytes(20)
TX_VERSION: Final = 1
P2PK_BUDGET: Final = 10
CONTRACT_BUDGET: Final = 60
GRAMS_PER_BUDGET_UNIT: Final = (
    100  # consensus: 1 compute-budget unit = 100 compute grams (KIP-25 / mass/units.rs)
)
FEE_MASS_SLACK: Final = 200
MAX_STANDARD_MASS: Final = 100_000  # standard transaction mass limit (relay policy)
MIN_RELAY_FEERATE: Final = (
    100  # sompi per gram: TN10 post-Toccata mempool minimum (rusty-kaspa #1004)
)
_HUGE_SOMPI: Final = (
    10**18
)  # used only to switch the (value dependent) storage mass off when measuring
MAX_FUNDING_INPUTS: Final = 16


class ChannelChain(Protocol):
    """The node operations channels need. `KaspaRpcChain` implements it; tests inject a fake."""

    async def utxos(self, address: str) -> list[dict[str, Any]]: ...

    async def feerate(self) -> int: ...

    async def virtual_daa_score(self) -> int: ...

    async def submit(self, tx: Any) -> str: ...

    async def aclose(self) -> None: ...


class KaspaRpcChain:
    """wRPC implementation (public resolver unless `rpc_url`), verified to be on `network` before first use.

    `network` is a canonical channel network (`testnet-10` default, or `mainnet` already resolved through
    `resolve_network(..., allow_mainnet=True)`)."""

    def __init__(
        self,
        rpc_url: str | None = None,
        connect_timeout_ms: int = 10_000,
        *,
        network: str = NETWORK_ID,
    ) -> None:
        if network not in ("testnet-10", "mainnet"):
            raise RpcError(f"unsupported channel network {network!r}")
        self._rpc_url = rpc_url
        self._timeout = connect_timeout_ms
        self._network = network
        self._rpc: Any = None

    async def _client(self) -> Any:
        if self._rpc is not None:
            return self._rpc
        network_id = kaspa.NetworkId(self._network)
        rpc: Any = (
            kaspa.RpcClient(url=self._rpc_url, network_id=network_id)
            if self._rpc_url
            else kaspa.RpcClient(resolver=kaspa.Resolver(), network_id=network_id)
        )
        try:
            await rpc.connect(
                timeout_duration=self._timeout, retry_interval=500, strategy="fallback"
            )
            info = await rpc.get_server_info()
        except Exception as exc:
            raise RpcError(f"cannot connect to a Kaspa node: {exc}") from exc
        if str(info.get("networkId")) != self._network:
            with contextlib.suppress(Exception):
                await rpc.disconnect()
            raise RpcError(f"refusing to continue: the node is not on {self._network}")
        self._rpc = rpc
        return rpc

    async def utxos(self, address: str) -> list[dict[str, Any]]:
        rpc = await self._client()
        try:
            response = await rpc.get_utxos_by_addresses({"addresses": [address]})
        except Exception as exc:
            raise RpcError(f"get_utxos_by_addresses failed: {exc}") from exc
        return [dict(entry) for entry in response["entries"]]

    async def feerate(self) -> int:
        rpc = await self._client()
        try:
            estimate = (await rpc.get_fee_estimate())["estimate"]
            # channel transactions are not time critical: prefer the normal bucket over the priority one
            normal = estimate.get("normalBuckets") or []
            bucket = normal[0] if normal else estimate["priorityBucket"]
            return int(bucket["feerate"])
        except Exception as exc:
            raise RpcError(f"get_fee_estimate failed: {exc}") from exc

    async def virtual_daa_score(self) -> int:
        rpc = await self._client()
        try:
            return int((await rpc.get_block_dag_info())["virtualDaaScore"])
        except Exception as exc:
            raise RpcError(f"get_block_dag_info failed: {exc}") from exc

    async def submit(self, tx: Any) -> str:
        rpc = await self._client()
        try:
            result = await rpc.submit_transaction(
                {"transaction": tx, "allowOrphan": False}
            )
        except Exception as exc:
            raise RpcError(f"submit_transaction failed: {exc}") from exc
        return str(result["transactionId"])

    async def aclose(self) -> None:
        if self._rpc is not None:
            rpc, self._rpc = self._rpc, None
            with contextlib.suppress(Exception):
                await rpc.disconnect()


# ----------------------------------------------------------------------------------------------- helpers


def entry_amount(entry: dict[str, Any]) -> int:
    return int(entry["utxoEntry"]["amount"])


def entry_outpoint(entry: dict[str, Any]) -> tuple[str, int]:
    outpoint = entry["outpoint"]
    return str(outpoint["transactionId"]), int(outpoint["index"])


def entry_daa(entry: dict[str, Any]) -> int:
    return int(entry["utxoEntry"]["blockDaaScore"])


def entry_covenant_id(entry: dict[str, Any]) -> str | None:
    covenant = entry["utxoEntry"].get("covenantId")
    return str(covenant).lower() if covenant else None


def find_entry(
    entries: list[dict[str, Any]], txid: str, index: int
) -> dict[str, Any] | None:
    for entry in entries:
        if entry_outpoint(entry) == (txid, index):
            return entry
    return None


def _bin(data: bytes | str) -> Any:
    """The kaspa SDK accepts `bytes` wherever its stubs say `Binary`."""
    return data


def spk_object(spk: bytes) -> kaspa.ScriptPublicKey:
    return kaspa.ScriptPublicKey(int.from_bytes(spk[:2], "big"), _bin(spk[2:].hex()))


def _input(
    entry: dict[str, Any],
    *,
    signature_script: bytes = b"",
    sequence: int = 0,
    budget: int = P2PK_BUDGET,
) -> kaspa.TransactionInput:
    outpoint = entry["outpoint"]
    entry = {**entry, "utxoEntry": {"covenantId": None, **entry["utxoEntry"]}}
    return kaspa.TransactionInput(
        kaspa.TransactionOutpoint(
            kaspa.Hash(outpoint["transactionId"]), outpoint["index"]
        ),
        _bin(signature_script),
        sequence=sequence,
        sig_op_count=0,
        compute_budget=budget,
        utxo=kaspa.UtxoEntryReference.from_dict(entry),
    )


def _network_id() -> Any:
    # Mass parameters (KIP-9 storage mass, compute mass) are identical on testnet-10 and mainnet, so the testnet-10
    # id is used for mass only; the network of a transaction is bound by its addresses and the covenant network byte.
    return kaspa.NetworkId(NETWORK_ID)


def _mass(tx: kaspa.Transaction) -> int:
    return int(kaspa.calculate_transaction_mass(_network_id(), tx))


def fee_mass(mass: int, budget: int) -> int:
    """The mass the fee is priced on: the SDK's `calculate_transaction_mass` (size, script-public-key and storage
    mass, KIP-9 storage mass dominating for a channel close: ~51k grams) PLUS the input's compute budget
    (`100 grams * budget`, 6000 for a contract input at budget 60; the SDK calculator does not count it) PLUS 200
    grams of slack. The node charges the max or the sum of its mass components, so this is an upper bound of
    what it charges; paying `fee_mass * rate` with `rate >= 1` therefore always clears the minimum relay fee."""
    return mass + GRAMS_PER_BUDGET_UNIT * budget + FEE_MASS_SLACK


def relay_mass(tx: kaspa.Transaction) -> int:
    """The mass the mempool's minimum-relay rule prices: `max(compute, ceil(transient / 2))` with the compute mass
    INCLUDING 100 grams per compute-budget unit, and the storage mass EXCLUDED (rusty-kaspa #1004,
    `check_transaction_standard.rs`). The SDK's `calculate_transaction_mass` returns the max of all components and
    omits the budget, so the storage mass is switched off by measuring a copy whose input and output values are huge
    (storage mass falls with value; compute and transient mass do not depend on values), then the budget is added."""
    data = tx.to_dict()
    for item in data["inputs"]:
        if item.get("utxo"):
            item["utxo"]["amount"] = _HUGE_SOMPI
    for out in data["outputs"]:
        out["value"] = _HUGE_SOMPI // 10
    measured = _mass(kaspa.Transaction.from_dict(data))
    budget = sum(int(item["computeBudget"]) for item in data["inputs"])
    return measured + GRAMS_PER_BUDGET_UNIT * budget


def clamp_feerate(
    estimate: int, mass: int, budget: int, cap_sompi: int, *, relay: int
) -> int:
    """The rate to pay, in sompi per fee-mass gram: `min(estimate, cap // fee_mass)`, raised if needed so that the
    fee is at least `MIN_RELAY_FEERATE * (relay + slack)` (the node's relay floor, `relay` = `relay_mass(tx)`; storage
    mass is not part of it). Refuses when the floor cannot be met under the cap, or above the standard mass limit.
    The fee is then `fee_mass * rate <= cap_sompi`."""
    if mass > MAX_STANDARD_MASS:
        raise ChannelTransactionError(
            f"transaction mass {mass} exceeds the standard relay limit {MAX_STANDARD_MASS}; the node would not relay it"
        )
    weight = fee_mass(mass, budget)
    ceiling = cap_sompi // weight
    min_fee = MIN_RELAY_FEERATE * (relay + FEE_MASS_SLACK)
    floor = -(-min_fee // weight)
    if ceiling < 1 or floor > ceiling:
        raise ChannelTransactionError(
            f"the minimum relay fee {min_fee} sompi (compute mass {relay}) exceeds the fee cap {cap_sompi} "
            f"(max_network_fee_sompi / max_miner_fee is too low for this transaction)"
        )
    return max(floor, min(int(estimate), ceiling))


def network_fee(mass: int, feerate: int, budget: int) -> int:
    return fee_mass(mass, budget) * feerate


def _tx(
    inputs: list[kaspa.TransactionInput],
    outputs: list[tuple[kaspa.ScriptPublicKey, int]],
    mass: int = 0,
) -> kaspa.Transaction:
    outs = [kaspa.TransactionOutput(value, spk) for spk, value in outputs]
    return kaspa.Transaction(
        TX_VERSION, inputs, outs, 0, _bin(SUBNETWORK_ID), 0, _bin(b""), mass
    )


def _redeem_push(redeem: bytes) -> bytes:
    return bytes.fromhex(kaspa.ScriptBuilder().add_data(_bin(redeem)).to_string())


def _tx_signature(
    tx: kaspa.Transaction, input_index: int, key: kaspa.PrivateKey
) -> bytes:
    """Schnorr signature over the input's sighash + SIGHASH_ALL byte (65 bytes), as the covenant's `sig` expects."""
    digest = bytes.fromhex(str(kaspa.compute_sighash(tx, input_index)))
    raw = bytes.fromhex(kaspa.sign_script_hash(digest.hex(), key))
    if len(raw) != 66 or raw[0] != 0x41:
        raise ChannelTransactionError(
            "unexpected signature encoding from the kaspa SDK"
        )
    return raw[1:]


# ----------------------------------------------------------------------------------------------- funding


@dataclass(frozen=True)
class FundingPlan:
    tx: kaspa.Transaction
    tx_id: str
    output_index: int
    fee_sompi: int
    change_sompi: int
    feerate: int


def build_funding_tx(
    wallet_entries: list[dict[str, Any]],
    wallet_key: kaspa.PrivateKey,
    wallet_address: str,
    channel_redeem: bytes,
    capacity_sompi: int,
    feerate: int,
    *,
    max_network_fee_sompi: int = DEFAULT_MAX_NETWORK_FEE_SOMPI,
    min_change_sompi: int = DEFAULT_MIN_CHANGE_SOMPI,
) -> FundingPlan:
    """Output 0 = `capacity` to the channel P2SH (a new covenant), output 1 = change to the wallet. Signed."""
    channel_spk = p2sh_spk_object(channel_redeem)
    wallet_spk = kaspa.pay_to_address_script(kaspa.Address(wallet_address))
    entries = sorted(
        (e for e in wallet_entries if entry_covenant_id(e) is None),
        key=lambda e: (-entry_amount(e), *entry_outpoint(e)),
    )[:MAX_FUNDING_INPUTS]
    total = 0
    last_fee = 0
    for count in range(1, len(entries) + 1):
        chosen = entries[:count]
        total = sum(entry_amount(e) for e in chosen)
        if total < capacity_sompi + min_change_sompi:
            continue
        fee = 0
        mass = 0
        for _ in range(4):
            # measure the SIGNED size: every P2PK input carries a 66-byte signature script (placeholder here)
            tx = _tx(
                [_input(e, signature_script=bytes(66)) for e in chosen],
                [
                    (channel_spk, capacity_sompi),
                    (wallet_spk, total - capacity_sompi - fee),
                ],
            )
            tx.populate_genesis_covenants(
                [kaspa.GenesisCovenantGroup(authorizing_input=0, outputs=[0])]
            )
            mass = _mass(tx)
            rate = clamp_feerate(
                feerate,
                mass,
                P2PK_BUDGET * count,
                max_network_fee_sompi,
                relay=relay_mass(tx),
            )
            new_fee = network_fee(mass, rate, P2PK_BUDGET * count)
            if new_fee == fee:
                break
            fee = new_fee
        last_fee = fee
        if fee > max_network_fee_sompi:
            raise ChannelTransactionError(
                f"network fee {fee} exceeds max_network_fee_sompi {max_network_fee_sompi}"
            )
        change = total - capacity_sompi - fee
        if change < min_change_sompi:
            continue
        final = _tx(
            [_input(e) for e in chosen],
            [(channel_spk, capacity_sompi), (wallet_spk, change)],
            mass,
        )
        final.populate_genesis_covenants(
            [kaspa.GenesisCovenantGroup(authorizing_input=0, outputs=[0])]
        )
        signed = kaspa.sign_transaction(final, [wallet_key], True)
        # `populate_genesis_covenants` rewrites the outputs but leaves the cached `id` stale (it is computed
        # without the covenant binding). The node hashes the covenant fields, so recompute explicitly.
        tx_id = str(signed.finalize())
        if str(signed.id) != tx_id:
            raise ChannelTransactionError(
                "funding transaction id is not stable after finalize"
            )
        return FundingPlan(signed, tx_id, 0, fee, change, rate)
    raise InsufficientFundsError(
        f"wallet cannot fund a {capacity_sompi}-sompi channel (needs capacity + fee {last_fee} + "
        f"{min_change_sompi} change; have {total} in the {len(entries)} largest UTXOs)"
    )


# ----------------------------------------------------------------------------------------------- refund


@dataclass(frozen=True)
class RefundPlan:
    tx: kaspa.Transaction
    tx_id: str
    fee_sompi: int
    payout_sompi: int
    feerate: int


def build_refund_tx(
    channel_entry: dict[str, Any],
    params: ChannelParams,
    buyer_key: kaspa.PrivateKey,
    refund_address: str,
    feerate: int,
    *,
    max_network_fee_sompi: int = DEFAULT_MAX_NETWORK_FEE_SOMPI,
    allow_mainnet: bool = False,
) -> RefundPlan:
    """Single output to the buyer; the input's relative lock (`sequence = timeout_daa`) is what `ageDaa` checks.

    Mainnet params need `allow_mainnet` (fails closed otherwise)."""
    compiled = compile_channel(
        params, xonly_pubkey_hex(buyer_key), allow_mainnet=allow_mainnet
    )
    redeem = bytes(compiled.bytecode)
    capacity = entry_amount(channel_entry)
    out_spk = kaspa.pay_to_address_script(kaspa.Address(refund_address))
    push = _redeem_push(redeem)

    def script(sig: bytes) -> bytes:
        return bytes(compiled.build_sig_script("refund", [sig])) + push

    def make(sigscript: bytes, payout: int, mass: int = 0) -> kaspa.Transaction:
        return _tx(
            [
                _input(
                    channel_entry,
                    signature_script=sigscript,
                    sequence=params.timeout_daa,
                    budget=CONTRACT_BUDGET,
                )
            ],
            [(out_spk, payout)],
            mass,
        )

    sized = make(script(bytes(65)), capacity)
    mass = _mass(sized)
    rate = clamp_feerate(
        feerate,
        mass,
        CONTRACT_BUDGET,
        max_network_fee_sompi,
        relay=relay_mass(sized),
    )
    fee = network_fee(mass, rate, CONTRACT_BUDGET)
    payout = capacity - fee
    if payout < MIN_OUTPUT_SOMPI:
        raise ChannelTransactionError("refund payout would be below the minimum output")
    unsigned = make(b"", payout)
    final = make(script(_tx_signature(unsigned, 0, buyer_key)), payout, mass)
    return RefundPlan(final, str(final.id), fee, payout, rate)


# ----------------------------------------------------------------------------------------------- close


@dataclass(frozen=True)
class ClosePlan:
    tx: kaspa.Transaction
    tx_id: str
    outputs: int
    merchant_sompi: int
    treasury_fee_sompi: int
    buyer_change_sompi: int
    miner_fee_sompi: int
    feerate: int

    @property
    def dust_to_miner(self) -> bool:
        """True when the miner fee exceeds the contract's `max_miner_fee` (a 2-output close)."""
        return self.miner_fee_sompi > MAX_MINER_FEE_SOMPI


def build_close_tx(
    channel_entry: dict[str, Any],
    channel: ChannelRead,
    voucher: Voucher,
    params: ChannelParams,
    merchant_key: kaspa.PrivateKey,
    feerate: int,
    *,
    allow_mainnet: bool = False,
) -> ClosePlan:
    """The close the covenant accepts: out 0 merchant `settled - fee`, out 1 treasury `fee`, and, when
    `capacity - settled - max_miner_fee >= 0.2 KAS`, out 2 buyer change `>= remainder - max_miner_fee`; otherwise
    exactly two outputs.

    WARNING: in the two-output form the contract allows no change output, so the WHOLE remainder
    (`capacity - settled`, up to just under 0.22 KAS) goes to the miner. That can exceed `max_miner_fee` (2_000_000
    sompi); it is contract-legal, so it is not blocked, but a warning is logged and `ClosePlan.dust_to_miner` is True.
    `params` must carry the channel's SNAPSHOT `merchant_pubkey`/`timeout_daa`, never live params."""
    settled = voucher.settled_sompi
    capacity = entry_amount(channel_entry)
    fee_bps = close_fee_bps_of(params)  # 100, or 150 for a channel on the earlier 1.5 % covenant
    if not closable(settled, fee_bps):
        raise ChannelNotClosableError(
            f"settled {settled} sompi is below the close threshold (needs settled - fee >= {MIN_OUTPUT_SOMPI})"
        )
    if settled > capacity:
        raise ChannelProtocolError("voucher settles more than the channel capacity")
    fee = close_fee(settled, fee_bps)
    remainder = capacity - settled
    three_outputs = remainder - MAX_MINER_FEE_SOMPI >= MIN_OUTPUT_SOMPI
    merchant_pub = bytes.fromhex(xonly_pubkey_hex(merchant_key))
    if xonly_pubkey_hex(merchant_key) != params.merchant_pubkey:
        raise ChannelProtocolError(
            "the merchant key does not match the channel's merchant_pubkey"
        )
    compiled = compile_channel(params, channel.buyer_pubkey, allow_mainnet=allow_mainnet)
    redeem = bytes(compiled.bytecode)
    push = _redeem_push(redeem)
    seller_spk = spk_object(p2pk_spk(merchant_pub))
    treasury_spk = kaspa.pay_to_address_script(kaspa.Address(params.treasury_address))
    buyer_spk = spk_object(p2pk_spk(bytes.fromhex(channel.buyer_pubkey)))
    voucher_sig = bytes.fromhex(voucher.sig)

    def outputs(miner_fee: int) -> list[tuple[kaspa.ScriptPublicKey, int]]:
        outs = [(seller_spk, settled - fee), (treasury_spk, fee)]
        if three_outputs:
            outs.append((buyer_spk, remainder - miner_fee))
        return outs

    def script(tx_sig: bytes) -> bytes:
        call = compiled.build_sig_script(
            "close", [tx_sig, voucher_sig, voucher.sequence, settled]
        )
        return bytes(call) + push

    def make(sigscript: bytes, miner_fee: int, mass: int = 0) -> kaspa.Transaction:
        return _tx(
            [
                _input(
                    channel_entry,
                    signature_script=sigscript,
                    sequence=0,
                    budget=CONTRACT_BUDGET,
                )
            ],
            outputs(miner_fee),
            mass,
        )

    sized = make(script(bytes(65)), 0)
    mass = _mass(sized)
    relay = relay_mass(sized)
    if three_outputs:
        # clamp the rate so the fee fits the contract's max_miner_fee; the leftover goes to the buyer's change
        rate = clamp_feerate(
            feerate, mass, CONTRACT_BUDGET, MAX_MINER_FEE_SOMPI, relay=relay
        )
        miner_fee = network_fee(mass, rate, CONTRACT_BUDGET)
    else:
        rate = feerate
        needed = max(
            network_fee(mass, rate, CONTRACT_BUDGET),
            MIN_RELAY_FEERATE * (relay + FEE_MASS_SLACK),
        )
        miner_fee = remainder
        if miner_fee < needed:
            raise ChannelTransactionError(
                f"two-output close leaves {remainder} sompi for the miner but {needed} are needed"
            )
    if miner_fee > MAX_MINER_FEE_SOMPI:
        logger.warning(
            "two-output close of channel %s sends the whole remainder (%d sompi) to the miner, above max_miner_fee %d",
            channel.channel_id,
            miner_fee,
            MAX_MINER_FEE_SOMPI,
        )
    unsigned = make(b"", miner_fee)
    final = make(script(_tx_signature(unsigned, 0, merchant_key)), miner_fee, mass)
    return ClosePlan(
        tx=final,
        tx_id=str(final.id),
        outputs=3 if three_outputs else 2,
        merchant_sompi=settled - fee,
        treasury_fee_sompi=fee,
        buyer_change_sompi=remainder - miner_fee if three_outputs else 0,
        miner_fee_sompi=miner_fee,
        feerate=rate,
    )


async def wait_for_entry(
    chain: ChannelChain,
    address: str,
    txid: str,
    index: int,
    *,
    timeout: float = 120.0,
    poll: float = 1.0,
) -> dict[str, Any]:
    """Poll the node's UTXO index until the output shows up (= accepted in a block)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        entry = find_entry(await chain.utxos(address), txid, index)
        if entry is not None:
            return entry
        if loop.time() >= deadline:
            raise ChannelTransactionError(
                f"output {txid}:{index} not seen at {address} within {timeout:.0f}s"
            )
        await asyncio.sleep(poll)
