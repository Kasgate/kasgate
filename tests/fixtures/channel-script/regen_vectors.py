#!/usr/bin/env python3
"""Regenerate gateway_vectors.json and open_vectors.json from channel.sil after the source changes.

Usage (kaspa==2.1.0 installed, run from anywhere):  python3 regen_vectors.py [path/to/channel.sil]

The vector INPUTS (keys, treasury, timeouts, outpoints, amounts) are kept as they are in the committed files; only the
values derived from the compiled script are recomputed: redeem, p2sh_spk, p2sh_address and, for the open vectors,
expected_covenant_id / expected_txid (stale pre-finalize id) / expected_finalize (the on-chain txid).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import kaspa
import kaspa.experimental.silverscript as ss

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
DEFAULT_SRC = REPO / "apps" / "gateway" / "app" / "channels" / "channel.sil"


def _spk_bytes(spk: kaspa.ScriptPublicKey) -> bytes:
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def _p2sh(redeem: bytes) -> tuple[bytes, str]:
    spk = kaspa.ScriptBuilder.from_script(redeem).create_pay_to_script_hash_script()
    return _spk_bytes(spk), str(kaspa.address_from_script_public_key(spk, "testnet").to_string())


def _compile(source: str, v: dict, treasury_spk: bytes) -> bytes:
    ctor = [bytes.fromhex(v["buyer"]), bytes.fromhex(v.get("seller") or v["merchant"]), treasury_spk, bytes([v["network"]]), v["timeout_daa"], v["max_miner_fee"]]
    return bytes(ss.compile(source, ctor).bytecode)


def _open_tx(v: dict, p2sh_spk: bytes) -> kaspa.Transaction:
    owner = bytes.fromhex(v["owner_spk"])
    owner_spk = kaspa.ScriptPublicKey(int.from_bytes(owner[:2], "big"), owner[2:].hex())
    chan = kaspa.ScriptPublicKey(int.from_bytes(p2sh_spk[:2], "big"), p2sh_spk[2:].hex())
    outpoint = kaspa.TransactionOutpoint(kaspa.Hash(v["outpoint_txid"]), v["outpoint_index"])
    utxo = kaspa.UtxoEntryReference.from_dict(
        {
            "address": None,
            "outpoint": {"transactionId": v["outpoint_txid"], "index": v["outpoint_index"]},
            "utxoEntry": {
                "amount": v["capacity"] + v["change"] + 100_000,
                "scriptPublicKey": {"version": int.from_bytes(owner[:2], "big"), "script": owner[2:].hex()},
                "blockDaaScore": 1,
                "isCoinbase": False,
                "covenantId": None,
            },
        }
    )
    tx_in = kaspa.TransactionInput(outpoint, b"", sequence=0, sig_op_count=0, compute_budget=10, utxo=utxo)
    outs = [kaspa.TransactionOutput(v["capacity"], chan), kaspa.TransactionOutput(v["change"], owner_spk)]
    return kaspa.Transaction(1, [tx_in], outs, 0, bytes(20), 0, b"", 0)


def main() -> None:
    src_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SRC
    source = src_path.read_text(encoding="utf-8")
    gw_path, open_path = HERE / "gateway_vectors.json", HERE / "open_vectors.json"

    gateway = json.loads(gw_path.read_text())
    for v in gateway:
        treasury = kaspa.pay_to_address_script(kaspa.Address(v["treasury_address"]))
        redeem = _compile(source, v, _spk_bytes(treasury))
        spk, address = _p2sh(redeem)
        v["redeem"], v["p2sh_spk"], v["p2sh_address"] = redeem.hex(), spk.hex(), address
    gw_path.write_text(json.dumps(gateway) + "\n")

    opens = json.loads(open_path.read_text())
    for v in opens:
        redeem = _compile(source, v, bytes.fromhex(v["treasury_spk"]))
        spk, address = _p2sh(redeem)
        v["redeem"], v["p2sh_spk"], v["p2sh_address"] = redeem.hex(), spk.hex(), address
        tx = _open_tx(v, spk)
        tx.populate_genesis_covenants([kaspa.GenesisCovenantGroup(authorizing_input=0, outputs=[0])])
        v["expected_covenant_id"] = tx.to_dict()["outputs"][0]["covenant"]["covenantId"]
        v["expected_txid"] = str(tx.id)
        v["expected_finalize"] = str(tx.finalize())
    open_path.write_text(json.dumps(opens) + "\n")
    print(f"regenerated {len(gateway)} gateway vectors and {len(opens)} open vectors from {src_path}")


if __name__ == "__main__":
    main()
