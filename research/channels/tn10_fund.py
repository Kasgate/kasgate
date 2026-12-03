"""ONE funding transfer (buyer.key -> channels_tn10 wallet), testnet-10 only, capped at 100 TKAS."""

import asyncio
import os
import sys
from pathlib import Path

from tn10_common import assert_testnet, connect, load_key, pay, wait_utxo, wallet_key_path

AMOUNT = 40 * 100_000_000
CAP = 100 * 100_000_000


async def main() -> None:
    assert AMOUNT <= CAP
    client = await connect()
    try:
        buyer_file = (os.environ.get("KASGATE_BUYER_KEY_FILE") or os.environ.get("KASGATE_TEST_PAYER_KEY_FILE") or "").strip()
        if not buyer_file:
            raise SystemExit("set KASGATE_BUYER_KEY_FILE or KASGATE_TEST_PAYER_KEY_FILE to the testnet buyer key file")
        buyer = load_key(Path(buyer_file))
        buyer_addr = buyer.to_public_key().to_address("testnet")
        wallet_addr = load_key(wallet_key_path()).to_public_key().to_address("testnet")
        assert_testnet(buyer_addr)
        assert_testnet(wallet_addr)
        entries = (await client.get_utxos_by_addresses({"addresses": [buyer_addr.to_string()]}))["entries"]
        entry = max(entries, key=lambda e: int(e["utxoEntry"]["amount"]))
        txid = await pay(client, buyer, entry, [(wallet_addr, AMOUNT)], buyer_addr)
        await wait_utxo(client, wallet_addr.to_string(), txid)
        print("funded", AMOUNT, "sompi txid", txid)
    finally:
        await client.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
