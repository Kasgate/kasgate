"""TESTNET-10 on-chain exercise of channel.sil (open, close variants, refund variants, mass). Testnet only.

Keys: the wallet key is loaded by path; test keys are derived from it in-process. Nothing secret is printed or written.
"""

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from kaspa import (
    GenesisCovenantGroup,
    PrivateKey,
    RpcClient,
    ScriptBuilder,
    ScriptPublicKey,
    Transaction,
    TransactionOutput,
    maximum_standard_transaction_mass,
    pay_to_address_script,
    sign_transaction,
)

from app.bip340 import sign_schnorr
from app.channels import ChannelNetwork, close_fee, voucher_digest
from tn10_common import (
    SUBNETWORK_ID,
    TX_VERSION,
    assert_testnet,
    connect,
    fee_for,
    feerate,
    load_key,
    mass_of,
    submit,
    utxo_input,
    wait_utxo,
    wallet_key_path,
)
from tn10_contract import Keys, compile_both, ctor_values, make_keys, p2pk_spk

CONTRACT_BUDGET = 60
TIMEOUT_AGE_DAA = 600
MAX_MINER_FEE = 2_000_000
CAP_A = 300_000_000
CAP_B = 100_000_000
SETTLED = 60_000_000
SEQ = 7
RESULTS = Path(__file__).parent / "results"
rows: list[dict[str, Any]] = []


def spk_obj(spk: bytes) -> ScriptPublicKey:
    return ScriptPublicKey(int.from_bytes(spk[:2], "big"), spk[2:].hex())


def redeem_push(redeem: bytes) -> bytes:
    return bytes.fromhex(ScriptBuilder().add_data(redeem).to_string())


def tx_sig(tx: Transaction, index: int, secret: bytes) -> bytes:
    from kaspa import compute_sighash

    digest = bytes.fromhex(str(compute_sighash(tx, index)))
    return sign_schnorr(digest, secret, os.urandom(32)) + b"\x01"


class Channel:
    def __init__(self, tag: str, capacity: int) -> None:
        self.keys: Keys = make_keys(tag)
        self.capacity = capacity
        self.compiled = compile_both(ctor_values(self.keys, TIMEOUT_AGE_DAA, MAX_MINER_FEE))
        self.redeem = self.compiled.redeem_v102
        self.spk = ScriptBuilder.from_script(self.redeem).create_pay_to_script_hash_script()
        self.entry: dict[str, Any] = {}
        self.covenant_id = ""

    def p2sh_address(self) -> str:
        from kaspa import address_from_script_public_key

        return address_from_script_public_key(self.spk, "testnet").to_string()


async def open_channel(
    client: RpcClient, wallet: PrivateKey, wallet_entry: dict[str, Any], chan: Channel
) -> dict[str, Any]:
    waddr = wallet.to_public_key().to_address("testnet")
    assert_testnet(waddr)
    rate = await feerate(client)
    total = int(wallet_entry["utxoEntry"]["amount"])
    fee = 0
    for _ in range(6):
        outs = [
            TransactionOutput(chan.capacity, chan.spk),
            TransactionOutput(total - chan.capacity - fee, pay_to_address_script(waddr)),
        ]
        tx = Transaction(TX_VERSION, [utxo_input(wallet_entry)], outs, 0, SUBNETWORK_ID, 0, b"", 0)
        tx.populate_genesis_covenants([GenesisCovenantGroup(authorizing_input=0, outputs=[0])])
        mass = mass_of(tx)
        new_fee = fee_for(mass, rate)
        if new_fee == fee:
            break
        fee = new_fee
    outs = [
        TransactionOutput(chan.capacity, chan.spk),
        TransactionOutput(total - chan.capacity - fee, pay_to_address_script(waddr)),
    ]
    tx = Transaction(TX_VERSION, [utxo_input(wallet_entry)], outs, 0, SUBNETWORK_ID, 0, b"", mass)
    tx.populate_genesis_covenants([GenesisCovenantGroup(authorizing_input=0, outputs=[0])])
    signed = sign_transaction(tx, [wallet], True)
    txid = await submit(client, signed)
    chan.entry = await wait_utxo(client, chan.p2sh_address(), txid)
    chan.covenant_id = str(chan.entry["utxoEntry"].get("covenantId"))
    change = await wait_utxo(client, waddr.to_string(), txid)
    rows.append({"step": f"open {chan.capacity} sompi", "txid": txid, "covenant_id": chan.covenant_id})
    return change


def voucher_sig(chan: Channel, sequence: int, settled: int, secret: bytes | None = None) -> bytes:
    digest = voucher_digest(ChannelNetwork.TESTNET_10, bytes.fromhex(chan.covenant_id), sequence, settled)
    return sign_schnorr(digest, secret or chan.keys.buyer, os.urandom(32))


async def build_spend(
    client: RpcClient,
    chan: Channel,
    entry_name: str,
    outputs: list[tuple[bytes, int]],
    *,
    close: bool,
    sequence_in: int,
    seller_secret: bytes | None = None,
    buyer_secret: bytes | None = None,
    zero_sig: bool = False,
    fee_mode: str = "auto",
    settled: int = SETTLED,
) -> Transaction:
    """outputs: (spk with 2-byte version, value); value None-like change handled by caller (value already final)."""

    def make(sigscript: bytes, fee: int) -> Transaction:
        outs = [TransactionOutput(v, spk_obj(s)) for s, v in outputs]
        return Transaction(
            TX_VERSION,
            [utxo_input(chan.entry, signature_script=sigscript, sequence=sequence_in, budget=CONTRACT_BUDGET)],
            outs,
            0,
            SUBNETWORK_ID,
            0,
            b"",
            0,
        )

    def script_for(tx: Transaction) -> bytes:
        if close:
            sig = bytes(65) if zero_sig else tx_sig(tx, 0, seller_secret or chan.keys.seller)
            call = chan.compiled.artifact.build_sig_script(
                "close", [sig, voucher_sig(chan, SEQ, settled), SEQ, settled]
            )
        else:
            call = chan.compiled.artifact.build_sig_script("refund", [tx_sig(tx, 0, buyer_secret or chan.keys.buyer)])
        return bytes(call) + redeem_push(chan.redeem)

    tx0 = make(b"", 0)
    tx1 = make(script_for(tx0), 0)
    tx1 = Transaction(TX_VERSION, tx1.inputs, tx1.outputs, 0, SUBNETWORK_ID, 0, b"", mass_of(tx1))
    return tx1


def reject_text(exc: Exception) -> str:
    return str(exc).replace("\n", " ")[:400]


async def attempt(client: RpcClient, name: str, expected: str, tx: Transaction) -> str | None:
    try:
        txid = await submit(client, tx)
        rows.append({"case": name, "expected": expected, "actual": "accepted", "txid": txid})
        return txid
    except Exception as exc:  # noqa: BLE001
        rows.append({"case": name, "expected": expected, "actual": "rejected", "node_message": reject_text(exc)})
        return None


async def utxo_age(client: RpcClient, chan: Channel) -> int:
    dag = await client.get_block_dag_info()
    return int(dag["virtualDaaScore"]) - int(chan.entry["utxoEntry"]["blockDaaScore"])


async def main() -> None:
    client = await connect()
    try:
        info = await client.get_server_info()
        dag = await client.get_block_dag_info()
        rows.append(
            {
                "toccata_evidence": {
                    "serverVersion": info["serverVersion"],
                    "networkId": info["networkId"],
                    "virtualDaaScore": int(dag["virtualDaaScore"]),
                    "toccata_tn10_daa": 467_579_632,
                }
            }
        )
        wallet = load_key(wallet_key_path())
        waddr = wallet.to_public_key().to_address("testnet")
        assert_testnet(waddr)
        entries = (await client.get_utxos_by_addresses({"addresses": [waddr.to_string()]}))["entries"]
        wentry = max(entries, key=lambda e: int(e["utxoEntry"]["amount"]))
        chan_a = Channel("A", CAP_A)
        chan_b = Channel("B", CAP_B)
        rows.append(
            {
                "bytecode_identity": {
                    "silverc_v1.0.2_sha256": hashlib.sha256(chan_a.compiled.redeem_v102).hexdigest(),
                    "sdk_bundled_sha256": hashlib.sha256(chan_a.compiled.redeem_sdk).hexdigest(),
                    "identical": chan_a.compiled.identical and chan_b.compiled.identical,
                }
            }
        )
        wentry = await open_channel(client, wallet, wentry, chan_a)
        await open_channel(client, wallet, wentry, chan_b)

        # ---------- Channel A ----------
        seller = p2pk_spk(chan_a.keys.pub("seller"))
        treasury = p2pk_spk(chan_a.keys.pub("treasury"))
        buyer = p2pk_spk(chan_a.keys.pub("buyer"))
        fee = close_fee(SETTLED)
        slack = 1_000_000  # leave this much for the miner fee (<= MAX_MINER_FEE)
        change = CAP_A - SETTLED - slack
        good = [(seller, SETTLED - fee), (treasury, fee), (buyer, change)]

        async def close_tx(outs: list[tuple[bytes, int]], **kw: Any) -> Transaction:
            return await build_spend(client, chan_a, "A", outs, close=True, sequence_in=0, **kw)

        await attempt(
            client, "close: output 1 (treasury fee) absent", "rejected", await close_tx([good[0], (buyer, change)])
        )
        await attempt(
            client,
            "close: treasury fee 1 sompi short",
            "rejected",
            await close_tx([good[0], (treasury, fee - 1), good[2]]),
        )
        await attempt(
            client,
            "close: wrong seller tx signature (TXSIG)",
            "rejected",
            await close_tx(good, seller_secret=chan_a.keys.treasury),
        )
        await attempt(
            client, "close: zeroed/missing seller tx signature (TXSIG)", "rejected", await close_tx(good, zero_sig=True)
        )
        age = await utxo_age(client, chan_a)
        refund_out = [
            (
                pay_to_address_script(waddr).version.to_bytes(2, "big")
                + bytes.fromhex(pay_to_address_script(waddr).script),
                CAP_A - 1_000_000,
            )
        ]
        early = await build_spend(client, chan_a, "A", refund_out, close=False, sequence_in=TIMEOUT_AGE_DAA)
        await attempt(client, f"refund before timeout (utxo age {age} < {TIMEOUT_AGE_DAA})", "rejected", early)
        mass_close3 = mass_of(await close_tx(good))
        close_id = await attempt(client, "close: exact fee, 3 outputs", "accepted", await close_tx(good))
        rows.append({"close_3out_tx_mass": mass_close3, "standard_limit": int(maximum_standard_transaction_mass())})

        # ---------- Channel B ----------
        while await utxo_age(client, chan_b) < TIMEOUT_AGE_DAA + 5:
            await asyncio.sleep(5)
        refund_b = [
            (
                pay_to_address_script(waddr).version.to_bytes(2, "big")
                + bytes.fromhex(pay_to_address_script(waddr).script),
                CAP_B - 1_000_000,
            )
        ]
        await attempt(
            client,
            "refund after timeout: wrong buyer tx signature (TXSIG)",
            "rejected",
            await build_spend(
                client, chan_b, "B", refund_b, close=False, sequence_in=TIMEOUT_AGE_DAA, buyer_secret=chan_b.keys.seller
            ),
        )
        await attempt(
            client,
            "refund after timeout: correct buyer signature",
            "accepted",
            await build_spend(client, chan_b, "B", refund_b, close=False, sequence_in=TIMEOUT_AGE_DAA),
        )
        _ = close_id
    finally:
        RESULTS.mkdir(exist_ok=True)
        (RESULTS / "tn10_results.json").write_text(json.dumps(rows, indent=2))
        await client.disconnect()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "gateway"))
    asyncio.run(main())
