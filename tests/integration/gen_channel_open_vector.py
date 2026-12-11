"""Generate `channel_open.vector.json`: the Python `ChannelBuyer.open` result for fixed inputs, the parity reference of the
JS `ChannelBuyer` (packages/js-client, tests/channel-open.test.ts).

Run from the repo root with an environment that has the kaspa SDK and `kasgate_client` (packages/buyer-sdk) installed:

    python tests/integration/gen_channel_open_vector.py            # rewrite channel_open.vector.json
    python tests/integration/gen_channel_open_vector.py --check    # exit 1 when the file differs

Everything but the Schnorr signatures is deterministic (the SDK signs with random aux data), so the vector holds the
transaction WITHOUT signature scripts (`signature_shape` describes them) plus the txid, which hashes everything except
the signature scripts. `finalize()` ids, covenant ids, mass, fee, change, the redeem script, the P2SH address and the
`POST /v1/channels` body are byte-exact expectations.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
import kaspa

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packages" / "buyer-sdk"))

from kasgate_client.channel_buyer import ChannelBuyer
from kasgate_client.channel_protocol import (
    COMPILER_VERSION,
    SOURCE_SHA256,
    VOUCHER_TAG,
    channel_address,
    redeem_script,
)

VECTOR_PATH = Path(__file__).with_name("channel_open.vector.json")
KEY_HEX = "11" * 32
MERCHANT = "22" * 32
SLUG = "vector-slug"
TREASURY = "kaspatest:qrsdls4p7fh6a59z75dsutyhm85akj87ylw6g9hx876a7ej7gnwz6h9n6ffl9"

PARAMS: dict[str, Any] = {
    "network": "testnet-10",
    "merchant_pubkey": MERCHANT,
    "treasury_address": TREASURY,
    "timeout_daa": 864_000,
    "min_capacity_sompi": 500_000_000,
    "max_miner_fee_sompi": 2_000_000,
    "price_sompi": 1_000_000,
    "source_sha256": SOURCE_SHA256,
    "compiler_version": COMPILER_VERSION,
    "voucher_tag": VOUCHER_TAG,
}


def wallet_address() -> str:
    key = kaspa.PrivateKey(KEY_HEX)
    return str(key.to_public_key().to_address("testnet").to_string())


def wallet_entry(
    txid: str, index: int, amount: int, daa: int, covenant: str | None = None
) -> dict[str, Any]:
    address = wallet_address()
    spk = "0000" + str(kaspa.pay_to_address_script(kaspa.Address(address)))
    return {
        "address": address,
        "outpoint": {"transactionId": txid, "index": index},
        "utxoEntry": {
            "amount": amount,
            "scriptPublicKey": spk,
            "blockDaaScore": daa,
            "isCoinbase": False,
            "covenantId": covenant,
        },
    }


CASES: list[dict[str, Any]] = [
    {
        "name": "single-utxo-feerate-1",
        "capacity_sompi": 600_000_000,
        "feerate": 1,
        "max_network_fee_sompi": 5_000_000,
        "entries": [wallet_entry("ab" * 32, 0, 2_000_000_000, 1000)],
    },
    {
        "name": "three-utxos-one-covenant-bound",
        "capacity_sompi": 1_500_000_000,
        "feerate": 5,
        "max_network_fee_sompi": 5_000_000,
        "entries": [
            wallet_entry("01" * 32, 1, 900_000_000, 2000),
            wallet_entry("02" * 32, 0, 900_000_000, 2001),
            wallet_entry("03" * 32, 2, 5_000_000_000, 2002, covenant="cc" * 32),
            wallet_entry("04" * 32, 3, 400_000_000, 2003),
        ],
    },
    {
        "name": "feerate-clamped-by-fee-cap",
        "capacity_sompi": 700_000_000,
        "feerate": 100_000,
        "max_network_fee_sompi": 1_000_000,
        "entries": [wallet_entry("cd" * 32, 7, 1_000_000_000, 3000)],
    },
]


class FakeChain:
    """Python-side chain: serves the wallet entries, then the funded covenant output once `submit` ran."""

    def __init__(
        self, entries: list[dict[str, Any]], feerate: int, channel_address_: str
    ) -> None:
        self.entries = entries
        self._feerate = feerate
        self._channel_address = channel_address_
        self.submitted: Any = None

    async def utxos(self, address: str) -> list[dict[str, Any]]:
        if address == self._channel_address and self.submitted is not None:
            out = self.submitted.to_dict()["outputs"][0]
            return [
                {
                    "address": address,
                    "outpoint": {"transactionId": str(self.submitted.id), "index": 0},
                    "utxoEntry": {
                        "amount": out["value"],
                        "scriptPublicKey": "0000" + out["scriptPublicKey"]["script"],
                        "blockDaaScore": 5000,
                        "isCoinbase": False,
                        "covenantId": out["covenant"]["covenantId"],
                    },
                }
            ]
        if address == wallet_address():
            return self.entries
        return []

    async def feerate(self) -> int:
        return self._feerate

    async def virtual_daa_score(self) -> int:
        return 5000

    async def submit(self, tx: Any) -> str:
        self.submitted = tx
        return str(tx.id)

    async def aclose(self) -> None:
        return None


def normalized_tx(tx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The transaction without signature scripts or wallet addresses, and the shape of the signature scripts."""
    out = json.loads(json.dumps(tx))
    shapes: list[dict[str, Any]] = []
    for item in out["inputs"]:
        sig = item.pop("signatureScript")
        shapes.append({"length": len(sig) // 2, "prefix": sig[:2], "suffix": sig[-2:]})
        item["utxo"].pop("address", None)
    return out, {"inputs": shapes}


async def run_case(case: dict[str, Any]) -> dict[str, Any]:
    redeem_hex = None
    posted: list[dict[str, Any]] = []
    from kasgate_client.channel_protocol import ChannelParams

    params = ChannelParams.model_validate(PARAMS)
    chain_address = channel_address(
        params,
        str(
            kaspa.PrivateKey(KEY_HEX).to_public_key().to_x_only_public_key().to_string()
        ),
    )
    chain = FakeChain(case["entries"], case["feerate"], chain_address)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=PARAMS)
        body = json.loads(request.content)
        posted.append(body)
        return httpx.Response(
            201,
            json={
                "channel_id": chain.submitted.to_dict()["outputs"][0]["covenant"][
                    "covenantId"
                ],
                "slug": body["slug"],
                "price_sompi": PARAMS["price_sompi"],
            },
        )

    with tempfile.TemporaryDirectory() as state_dir:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            buyer = ChannelBuyer(
                KEY_HEX,
                "https://gateway.example",
                state_dir=state_dir,
                chain=chain,
                http_client=http,
                max_network_fee_sompi=case["max_network_fee_sompi"],
            )
            record = await buyer.open(SLUG, case["capacity_sompi"])
            await buyer.aclose()
    tx = chain.submitted.to_dict()
    tx_norm, signature_shape = normalized_tx(tx)
    pub = record.buyer_pubkey
    redeem_hex = redeem_script(params, pub).hex()
    change = tx["outputs"][1]["value"]
    # The Python SDK now signs the registration (`buyer_sig`, random aux data, so not reproducible) and sends
    # `expected_price_sompi`; the JS client does not yet, so this parity vector keeps the legacy five-field body (no buyer_sig, expected_price_sompi or merchant_pubkey).
    # The signed fields are checked in packages/buyer-sdk/tests/test_channels_open_signature.py.
    signed_body = dict(posted[0])
    assert len(signed_body.pop("buyer_sig")) == 128
    assert signed_body.pop("expected_price_sompi") == PARAMS["price_sompi"]
    assert signed_body.pop("merchant_pubkey") == PARAMS["merchant_pubkey"]  # sent and signed since the Private 402 fix
    return {
        "name": case["name"],
        "capacity_sompi": case["capacity_sompi"],
        "feerate": case["feerate"],
        "max_network_fee_sompi": case["max_network_fee_sompi"],
        "entries": case["entries"],
        "expected": {
            "buyer_pubkey": pub,
            "redeem": redeem_hex,
            "channel_address": channel_address(params, pub),
            "txid": str(chain.submitted.id),
            "covenant_id": record.covenant_id,
            "mass": tx["mass"],
            "fee_sompi": sum(i["utxo"]["amount"] for i in tx["inputs"])
            - tx["outputs"][0]["value"]
            - change,
            "change_sompi": change,
            "tx_without_signatures": tx_norm,
            "signature_shape": signature_shape,
            "register_body": signed_body,
            "record": {
                "status": record.status,
                "funding_txid": record.funding_txid,
                "output_index": record.output_index,
                "capacity_sompi": record.capacity_sompi,
                "price_sompi": record.price_sompi,
                "open_daa": record.open_daa,
            },
        },
    }


async def build() -> dict[str, Any]:
    return {
        "description": "Python ChannelBuyer.open results for fixed inputs (parity reference of the JS ChannelBuyer)",
        "key_hex": KEY_HEX,
        "wallet_address": wallet_address(),
        "slug": SLUG,
        "params": PARAMS,
        "cases": [await run_case(case) for case in CASES],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = json.dumps(asyncio.run(build()), indent=2, sort_keys=True) + "\n"
    if args.check:
        if not VECTOR_PATH.exists() or json.loads(
            VECTOR_PATH.read_text()
        ) != json.loads(text):
            print(
                f"{VECTOR_PATH.name} is stale; run gen_channel_open_vector.py",
                file=sys.stderr,
            )
            return 1
        return 0
    VECTOR_PATH.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
