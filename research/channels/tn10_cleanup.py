"""Step 5: refund any still-locked test channels and sweep every test-key output back to the wallet. Testnet only."""

import asyncio
import json
from pathlib import Path
from typing import Any

from kaspa import pay_to_address_script

from tn10_common import assert_testnet, connect, load_key, pay, submit, wait_utxo, wallet_key_path
from tn10_contract import make_keys
from tn10_run import TIMEOUT_AGE_DAA, Channel, build_spend

TAGS = ["A", *[f"M{i}" for i in range(6)]]


async def main() -> None:
    client = await connect()
    log: list[dict[str, Any]] = []
    try:
        wallet = load_key(wallet_key_path())
        waddr = wallet.to_public_key().to_address("testnet")
        assert_testnet(waddr)
        wspk = pay_to_address_script(waddr)
        wout = wspk.version.to_bytes(2, "big") + bytes.fromhex(wspk.script)
        for tag in TAGS:
            chan = Channel(tag, 0)
            entries = (await client.get_utxos_by_addresses({"addresses": [chan.p2sh_address()]}))["entries"]
            for entry in entries:
                chan.entry = dict(entry)
                value = int(entry["utxoEntry"]["amount"])
                tx = await build_spend(
                    client, chan, tag, [(wout, value - 1_000_000)], close=False, sequence_in=TIMEOUT_AGE_DAA
                )
                txid = await submit(client, tx)
                await wait_utxo(client, waddr.to_string(), txid)
                log.append({"action": "refund locked channel", "tag": tag, "amount_sompi": value, "txid": txid})
            keys = make_keys(tag)
            for role in ("seller", "treasury", "buyer"):
                key = keys.kaspa_key(role)
                addr = key.to_public_key().to_address("testnet")
                assert_testnet(addr)
                utxos = (await client.get_utxos_by_addresses({"addresses": [addr.to_string()]}))["entries"]
                for entry in utxos:
                    txid = await pay(client, key, entry, [], waddr)
                    await wait_utxo(client, waddr.to_string(), txid)
                    log.append(
                        {
                            "action": f"sweep {role}",
                            "tag": tag,
                            "amount_sompi": int(entry["utxoEntry"]["amount"]),
                            "txid": txid,
                        }
                    )
        entries = (await client.get_utxos_by_addresses({"addresses": [waddr.to_string()]}))["entries"]
        balance = sum(int(e["utxoEntry"]["amount"]) for e in entries)
        log.append(
            {"wallet_balance_sompi": balance, "funded_sompi": 4_000_000_000, "net_cost_sompi": 4_000_000_000 - balance}
        )
    finally:
        Path(__file__).parent.joinpath("results", "tn10_cleanup.json").write_text(json.dumps(log, indent=2))
        await client.disconnect()
    print(json.dumps(log[-1]))


if __name__ == "__main__":
    asyncio.run(main())
