"""Shared TESTNET-10-only helpers (no key material is ever printed or stored here)."""

import asyncio
import os
from pathlib import Path
from typing import Any, Final

from kaspa import (
    Address,
    Hash,
    PrivateKey,
    RpcClient,
    Transaction,
    TransactionInput,
    TransactionOutpoint,
    TransactionOutput,
    UtxoEntryReference,
    calculate_transaction_mass,
    pay_to_address_script,
    sign_transaction,
)

NETWORK_ID: Final = "testnet-10"
NETWORK_TYPE: Final = "testnet"
PREFIX: Final = "kaspatest"
SUBNETWORK_ID: Final = bytes(20)
TX_VERSION: Final = 1
COMPUTE_BUDGET: Final = 10
GRAMS_PER_BUDGET_UNIT: Final = 100
FEE_MASS_SLACK: Final = 200


def wallet_key_path() -> Path:
    """Testnet-10 wallet key file, from KASGATE_CHANNELS_TN10_KEY_FILE only (no hard-coded path)."""
    raw = os.environ.get("KASGATE_CHANNELS_TN10_KEY_FILE", "").strip()
    if not raw:
        raise SystemExit("set KASGATE_CHANNELS_TN10_KEY_FILE to the testnet-10 wallet key file")
    return Path(raw)


def load_key(path: Path) -> PrivateKey:
    return PrivateKey(path.read_text().strip())


def assert_testnet(address: Address | str) -> None:
    text = address if isinstance(address, str) else address.to_string()
    if not text.startswith(PREFIX + ":"):
        raise SystemExit("refusing to broadcast: address is not kaspatest")


async def connect() -> RpcClient:
    from kaspa import Resolver

    client = RpcClient(resolver=Resolver(), network_id=NETWORK_ID)
    await client.connect()
    info = await client.get_server_info()
    if info["networkId"] != NETWORK_ID:
        raise SystemExit("refusing to continue: node is not testnet-10")
    return client


async def feerate(client: RpcClient) -> int:
    estimate = await client.get_fee_estimate()
    return int(estimate["estimate"]["priorityBucket"]["feerate"])


def utxo_input(
    entry: dict[str, Any], *, signature_script: bytes = b"", sequence: int = 0, budget: int = COMPUTE_BUDGET
) -> TransactionInput:
    outpoint = entry["outpoint"]
    return TransactionInput(
        TransactionOutpoint(Hash(outpoint["transactionId"]), outpoint["index"]),
        signature_script,
        sequence=sequence,
        sig_op_count=0,
        compute_budget=budget,
        utxo=UtxoEntryReference.from_dict(entry),
    )


def mass_of(tx: Transaction) -> int:
    return int(calculate_transaction_mass(NETWORK_ID, tx))


def fee_for(mass: int, rate: int, budget: int = COMPUTE_BUDGET) -> int:
    return (mass + GRAMS_PER_BUDGET_UNIT * budget + FEE_MASS_SLACK) * rate


async def submit(client: RpcClient, tx: Transaction) -> str:
    result = await client.submit_transaction({"transaction": tx, "allowOrphan": False})
    return str(result["transactionId"])


async def wait_utxo(client: RpcClient, address: str, txid: str, timeout: float = 120) -> dict[str, Any]:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        result = await client.get_utxos_by_addresses({"addresses": [address]})
        for entry in result["entries"]:
            if entry["outpoint"]["transactionId"] == txid:
                return dict(entry)
        await asyncio.sleep(1)
    raise TimeoutError(f"{txid} not seen at {address}")


async def pay(
    client: RpcClient, key: PrivateKey, entry: dict[str, Any], outputs: list[tuple[Address, int]], change: Address
) -> str:
    """Spend one P2PK UTXO to `outputs` plus change (fee from change). Testnet only."""
    for address, _ in outputs:
        assert_testnet(address)
    assert_testnet(change)
    rate = await feerate(client)
    total_in = int(entry["utxoEntry"]["amount"])
    spend = sum(v for _, v in outputs)
    fee = 0
    mass = 0
    for _ in range(5):
        tx_outs = [TransactionOutput(v, pay_to_address_script(a)) for a, v in outputs]
        tx_outs.append(TransactionOutput(total_in - spend - fee, pay_to_address_script(change)))
        draft = Transaction(TX_VERSION, [utxo_input(entry)], tx_outs, 0, SUBNETWORK_ID, 0, b"", 0)
        mass = mass_of(draft)
        new_fee = fee_for(mass, rate)
        if new_fee == fee:
            break
        fee = new_fee
    tx_outs = [TransactionOutput(v, pay_to_address_script(a)) for a, v in outputs]
    tx_outs.append(TransactionOutput(total_in - spend - fee, pay_to_address_script(change)))
    tx = Transaction(TX_VERSION, [utxo_input(entry)], tx_outs, 0, SUBNETWORK_ID, 0, b"", mass)
    signed = sign_transaction(tx, [key], True)
    return await submit(client, signed)
