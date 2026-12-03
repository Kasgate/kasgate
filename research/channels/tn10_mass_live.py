"""Empirical step 4: open one small channel per grid case on TN10 and submit the real close; record node verdict."""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from app.channels import close_fee
from tn10_common import assert_testnet, connect, load_key, wallet_key_path
from tn10_contract import p2pk_spk
from tn10_run import Channel, build_spend, mass_of, open_channel

# (payout, change or None). Run 1 (default) used change=20_000_000, which the contract (correctly) treats as "no change
# output" mode because remainder - max_miner_fee < MIN_OUT; run 2 (`--rerun`) uses change=22_000_000, the smallest
# representable "around 0.2 KAS" change.
FIRST = [
    (20_000_000, None),
    (20_000_000, 20_000_000),
    (20_000_000, 60_000_000),
    (60_000_000, None),
    (60_000_000, 20_000_000),
    (60_000_000, 60_000_000),
]
RERUN = [(20_000_000, 22_000_000), (60_000_000, 22_000_000)]
CASES = RERUN if "--rerun" in sys.argv else FIRST
OUT_NAME = "tn10_mass_live_rerun.json" if "--rerun" in sys.argv else "tn10_mass_live.json"


async def main() -> None:
    client = await connect()
    rows: list[dict[str, Any]] = []
    try:
        wallet = load_key(wallet_key_path())
        waddr = wallet.to_public_key().to_address("testnet")
        assert_testnet(waddr)
        for index, (payout, change) in enumerate(CASES):
            entries = (await client.get_utxos_by_addresses({"addresses": [waddr.to_string()]}))["entries"]
            wentry = max(entries, key=lambda e: int(e["utxoEntry"]["amount"]))
            fee = close_fee(payout + 20_000_000)
            settled = payout + fee
            capacity = settled + (change + 1_000_000 if change else 1_000_000)
            chan = Channel(f"M{index}", capacity)
            await open_channel(client, wallet, wentry, chan)
            outs = [(p2pk_spk(chan.keys.pub("seller")), payout), (p2pk_spk(chan.keys.pub("treasury")), fee)]
            if change:
                outs.append((p2pk_spk(chan.keys.pub("buyer")), change))
            tx = await build_spend(client, chan, "M", outs, close=True, sequence_in=0, settled=settled)
            label = f"{len(outs)}-out payout {payout / 1e8:g} KAS" + (f" change {change / 1e8:g} KAS" if change else "")
            try:
                txid = await client.submit_transaction({"transaction": tx, "allowOrphan": False})
                rows.append(
                    {
                        "case": label,
                        "outputs_sompi": [v for _, v in outs],
                        "wallet_estimator_mass": mass_of(tx),
                        "node": "accepted",
                        "txid": txid["transactionId"],
                    }
                )
            except Exception as exc:  # noqa: BLE001
                rows.append(
                    {
                        "case": label,
                        "outputs_sompi": [v for _, v in outs],
                        "wallet_estimator_mass": mass_of(tx),
                        "node": "rejected",
                        "message": str(exc).replace("\n", " ")[:400],
                    }
                )
            print(rows[-1]["case"], rows[-1]["node"], flush=True)
    finally:
        Path(__file__).parent.joinpath("results", OUT_NAME).write_text(json.dumps(rows, indent=2))
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
