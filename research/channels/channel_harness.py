"""Local, no-funds exercise of channel.sil through SilverScript `debug_call` (no node, no network, no broadcast).

All keys are throwaway: generated in memory per run, never printed or stored.
"""

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "gateway"))

import kaspa.experimental.silverscript as silverscript  # noqa: E402

from app.bip340 import public_key_from_secret, sign_schnorr  # noqa: E402
from app.channels import VOUCHER_TAG, ChannelNetwork, close_fee, voucher_digest  # noqa: E402
from app.channels.voucher import MIN_OUTPUT_SOMPI  # noqa: E402

CONTRACT_PATH: Final = Path(__file__).with_name("channel.sil")
SOURCE_FULL: Final = CONTRACT_PATH.read_text(encoding="utf-8")
# `checkSig` (transaction-signature) lines are tagged `// TXSIG`. debug_call cannot reproduce the synthetic
# transaction's sighash, so the logic variant drops exactly those lines to exercise everything else.
SOURCE_LOGIC: Final = "\n".join(line for line in SOURCE_FULL.splitlines() if "// TXSIG" not in line)

CAPACITY: Final = 100_000_000_000  # 1000 KAS
MAX_MINER_FEE: Final = 1_000_000
TIMEOUT_AGE_DAA: Final = 864_000
DUMMY_TX_SIG: Final = bytes(65)


def p2pk_spk(pubkey: bytes) -> bytes:
    """Serialized script public key: version u16 (0) || 0x20 || x-only pubkey || OP_CHECKSIG."""
    return b"\x00\x00\x20" + pubkey + b"\xac"


def out_script(spk: bytes) -> str:
    """debug_call output `script` is the script bytes without the 2-byte version prefix."""
    return spk[2:].hex()


@dataclass(frozen=True)
class Outcome:
    success: bool
    failing_statement: str | None


@dataclass
class ChannelFixture:
    network: ChannelNetwork = ChannelNetwork.TESTNET_10
    covenant_id: bytes = field(default_factory=lambda: os.urandom(32))
    buyer_secret: bytes = field(default_factory=lambda: os.urandom(32))
    seller_secret: bytes = field(default_factory=lambda: os.urandom(32))
    treasury_pubkey: bytes = field(default_factory=lambda: public_key_from_secret(os.urandom(32)))

    @property
    def buyer(self) -> bytes:
        return public_key_from_secret(self.buyer_secret)

    @property
    def seller(self) -> bytes:
        return public_key_from_secret(self.seller_secret)

    @property
    def treasury_spk(self) -> bytes:
        return p2pk_spk(self.treasury_pubkey)

    def ctor(self) -> list[Any]:
        return [self.buyer, self.seller, self.treasury_spk, bytes([int(self.network)]), TIMEOUT_AGE_DAA, MAX_MINER_FEE]

    def voucher_sig(
        self,
        sequence: int,
        settled: int,
        *,
        secret: bytes | None = None,
        network: ChannelNetwork | None = None,
        covenant_id: bytes | None = None,
        tag: str = VOUCHER_TAG,
    ) -> bytes:
        digest = voucher_digest(network or self.network, covenant_id or self.covenant_id, sequence, settled)
        if tag != VOUCHER_TAG:
            import hashlib

            tag_hash = hashlib.sha256(tag.encode("ascii")).digest()
            message = bytes([int(network or self.network)]) + (covenant_id or self.covenant_id)
            message += sequence.to_bytes(8, "little") + settled.to_bytes(8, "little")
            digest = hashlib.sha256(tag_hash + tag_hash + message).digest()
        return sign_schnorr(digest, secret or self.buyer_secret, os.urandom(32))

    def good_outputs(self, settled: int, *, capacity: int = CAPACITY) -> list[dict[str, Any]]:
        fee = close_fee(settled)
        outputs: list[dict[str, Any]] = [
            {"value": settled - fee, "script": out_script(p2pk_spk(self.seller))},
            {"value": fee, "script": out_script(self.treasury_spk)},
        ]
        remainder = capacity - settled
        if remainder - MAX_MINER_FEE >= MIN_OUTPUT_SOMPI:
            outputs.append({"value": remainder - MAX_MINER_FEE, "script": out_script(p2pk_spk(self.buyer))})
        return outputs

    def close(
        self,
        *,
        sequence: int = 5,
        settled: int = 60_000_000,
        signed_sequence: int | None = None,
        signed_settled: int | None = None,
        signature: bytes | None = None,
        outputs: list[dict[str, Any]] | None = None,
        capacity: int = CAPACITY,
        full_source: bool = False,
        seller_sig: bytes = DUMMY_TX_SIG,
    ) -> Outcome:
        sig = signature or self.voucher_sig(
            sequence if signed_sequence is None else signed_sequence,
            settled if signed_settled is None else signed_settled,
        )
        scenario: dict[str, Any] = {
            "inputs": [{"utxo_value": capacity, "covenant_id": self.covenant_id.hex(), "sequence": 0}],
            "outputs": outputs if outputs is not None else self.good_outputs(settled, capacity=capacity),
        }
        return _run(
            SOURCE_FULL if full_source else SOURCE_LOGIC,
            "close",
            [seller_sig, sig, sequence, settled],
            self.ctor(),
            scenario,
        )

    def refund(self, *, input_age: int, full_source: bool = False) -> Outcome:
        scenario: dict[str, Any] = {
            "inputs": [{"utxo_value": CAPACITY, "covenant_id": self.covenant_id.hex(), "sequence": input_age}],
            "outputs": [{"value": CAPACITY - MAX_MINER_FEE, "script": out_script(p2pk_spk(self.buyer))}],
        }
        return _run(SOURCE_FULL if full_source else SOURCE_LOGIC, "refund", [DUMMY_TX_SIG], self.ctor(), scenario)


def _run(source: str, entry: str, args: list[Any], ctor: list[Any], scenario: dict[str, Any]) -> Outcome:
    result = silverscript.debug_call(source, entry, args=args, constructor_args=ctor, tx=scenario)
    if result.success:
        return Outcome(True, None)
    failure = result.failure
    if failure is None or not failure.frames:
        return Outcome(False, str(result.error))
    line = failure.frames[0].line
    if line is None:
        return Outcome(False, str(result.error))
    return Outcome(False, source.splitlines()[line - 1].strip())
