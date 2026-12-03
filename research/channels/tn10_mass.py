"""Step 4 (mass grid, nothing broadcast) and step 5 (sweep test-key leftovers back to the wallet). Testnet only."""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from kaspa import (
    ScriptBuilder,
    Transaction,
    TransactionOutput,
    UtxoEntryReference,
    address_from_script_public_key,
    calculate_storage_mass,
    maximum_standard_transaction_mass,
)

from app.channels import close_fee
from tn10_common import (
    NETWORK_ID,
    SUBNETWORK_ID,
    TX_VERSION,
    assert_testnet,
    connect,
    load_key,
    mass_of,
    pay,
    utxo_input,
    wait_utxo,
    wallet_key_path,
)
from tn10_contract import compile_both, ctor_values, make_keys, p2pk_spk
from tn10_run import CONTRACT_BUDGET, MAX_MINER_FEE, TIMEOUT_AGE_DAA, redeem_push, spk_obj

KAS = 100_000_000
LIMIT = int(maximum_standard_transaction_mass())


def grid() -> list[dict[str, Any]]:
    keys = make_keys("A")
    compiled = compile_both(ctor_values(keys, TIMEOUT_AGE_DAA, MAX_MINER_FEE))
    redeem = compiled.redeem_v102
    spk = ScriptBuilder.from_script(redeem).create_pay_to_script_hash_script()
    call = bytes(compiled.artifact.build_sig_script("close", [bytes(65), bytes(64), 7, 60_000_000])) + redeem_push(
        redeem
    )
    seller, treasury, buyer = (p2pk_spk(keys.pub(r)) for r in ("seller", "treasury", "buyer"))
    out: list[dict[str, Any]] = []
    cases: list[tuple[str, int, int | None]] = []  # (label, payout, change or None for the 2-output form)
    for payout in (20_000_000, 60_000_000):
        cases.append((f"2-out payout {payout / KAS:g}", payout, None))
        for change in (20_000_000, 60_000_000):
            cases.append((f"3-out payout {payout / KAS:g} change {change / KAS:g}", payout, change))
    for label, payout, change in cases:
        fee = close_fee(payout + 20_000_000)
        settled = payout + fee
        assert close_fee(settled) == fee
        capacity = settled + (change + 1_000_000 if change else 1_000_000)
        outs = [(seller, payout), (treasury, fee)] + ([(buyer, change)] if change else [])
        entry = UtxoEntryReference.from_dict(
            {
                "address": address_from_script_public_key(spk, "testnet").to_string(),
                "outpoint": {"transactionId": "11" * 32, "index": 0},
                "utxoEntry": {
                    "amount": capacity,
                    "scriptPublicKey": {"version": spk.version, "script": spk.script},
                    "blockDaaScore": 0,
                    "isCoinbase": False,
                    "covenantId": "22" * 32,
                },
            }
        )
        del entry
        entry_dict = {
            "address": address_from_script_public_key(spk, "testnet").to_string(),
            "outpoint": {"transactionId": "11" * 32, "index": 0},
            "utxoEntry": {
                "amount": capacity,
                "scriptPublicKey": {"version": spk.version, "script": spk.script},
                "blockDaaScore": 0,
                "isCoinbase": False,
                "covenantId": "22" * 32,
            },
        }
        tx = Transaction(
            TX_VERSION,
            [utxo_input(entry_dict, signature_script=call, budget=CONTRACT_BUDGET)],
            [TransactionOutput(v, spk_obj(s)) for s, v in outs],
            0,
            SUBNETWORK_ID,
            0,
            b"",
            0,
        )
        total = mass_of(tx)
        storage = calculate_storage_mass(NETWORK_ID, [capacity], [v for _, v in outs])
        out.append(
            {
                "case": label,
                "outputs_sompi": [v for _, v in outs],
                "capacity_sompi": capacity,
                "tx_mass_total": total,
                "storage_mass_value_only": storage,
                "standard_limit": LIMIT,
                "standard": total <= LIMIT,
            }
        )
    return out


async def sweep() -> dict[str, Any]:
    client = await connect()
    try:
        wallet = load_key(wallet_key_path())
        waddr = wallet.to_public_key().to_address("testnet")
        assert_testnet(waddr)
        swept: list[dict[str, Any]] = []
        keys = make_keys("A")
        for role in ("seller", "treasury", "buyer"):
            key = keys.kaspa_key(role)
            addr = key.to_public_key().to_address("testnet")
            assert_testnet(addr)
            entries = (await client.get_utxos_by_addresses({"addresses": [addr.to_string()]}))["entries"]
            for entry in entries:
                txid = await pay(client, key, entry, [], waddr)
                await wait_utxo(client, waddr.to_string(), txid)
                swept.append({"from": role, "amount_sompi": int(entry["utxoEntry"]["amount"]), "txid": txid})
        entries = (await client.get_utxos_by_addresses({"addresses": [waddr.to_string()]}))["entries"]
        balance = sum(int(e["utxoEntry"]["amount"]) for e in entries)
        return {"swept": swept, "wallet_balance_sompi": balance, "wallet_utxos": len(entries)}
    finally:
        await client.disconnect()


async def main() -> None:
    result = {"mass_grid": grid()}
    if "--sweep" in sys.argv:
        result["sweep"] = await sweep()
    Path(__file__).parent.joinpath("results", "tn10_mass.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
