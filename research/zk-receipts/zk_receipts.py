"""Reference (off-circuit) implementation of the kasgate ZK receipts trial commitment.

Research only (Phase 4A PR 8). Nothing here touches the gateway, the SDKs or any payment path.

Digest of one receipt (unchanged kasgate-receipt-v1 rules, reused from the buyer SDK):
    digest = SHA-256(JCS(canonical receipt object without gateway_signature))
i.e. SHA-256 of exactly the bytes whose BIP-340 tagged hash the gateway signs.

Batch commitment (N = 1..8 digests, fixed 8-slot tree of depth 3):
    leaf_i  = SHA-256(0x00 || digest_i)            for i <  N
    leaf_i  = EMPTY = SHA-256(0x02)                for i >= N   (constant, never a digest)
    node    = SHA-256(0x01 || left || right)
    T       = node over the 8 leaves (slot order = batch order)
    R       = SHA-256(b"kasgate-zk-receipts-v1" || u8(N) || T)   (22 + 1 + 32 = 55 bytes)
    root_fe = int.from_bytes(R, "big") mod 2**253   (top 3 bits of R cleared; < BN254 r)

Groth16 public inputs, in order: [root_fe, N]. On the Kaspa stack each is an Fr encoded as
32 bytes little-endian (arkworks canonical), see tn10/.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(REPO / "packages" / "buyer-sdk"))

from kasgate_client.receipt import (  # noqa: E402  (path set above)
    jcs_dumps,
    parse_delivery_receipt,
    verify_receipt,
)

MAX_N = 8
DEPTH = 3
SCHEME_TAG = b"kasgate-zk-receipts-v1"
LEAF_PREFIX = b"\x00"
NODE_PREFIX = b"\x01"
EMPTY_PREIMAGE = b"\x02"
ROOT_BITS = 253
BN254_R = 21888242871839275222246405745257275088548364400416034343698204186575808495617

EMPTY_LEAF = hashlib.sha256(EMPTY_PREIMAGE).digest()


def receipt_signed_bytes(receipt: Any) -> bytes:
    """JCS bytes the gateway signs (the receipt without gateway_signature), via the buyer SDK."""
    return bytes(jcs_dumps(parse_delivery_receipt(receipt).canonical_dict()))


def receipt_digest(receipt: Any) -> bytes:
    return hashlib.sha256(receipt_signed_bytes(receipt)).digest()


def leaf_hash(digest: bytes) -> bytes:
    if len(digest) != 32:
        raise ValueError("digest must be 32 bytes")
    return hashlib.sha256(LEAF_PREFIX + digest).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(NODE_PREFIX + left + right).digest()


def _leaves(digests: Sequence[bytes]) -> list[bytes]:
    n = len(digests)
    if not 1 <= n <= MAX_N:
        raise ValueError("N must be in 1..8")
    return [leaf_hash(d) for d in digests] + [EMPTY_LEAF] * (MAX_N - n)


def tree_root(digests: Sequence[bytes]) -> bytes:
    level = _leaves(digests)
    while len(level) > 1:
        level = [node_hash(level[i], level[i + 1]) for i in range(0, len(level), 2)]
    return level[0]


def batch_root(digests: Sequence[bytes]) -> bytes:
    """R, the 32-byte SHA-256 batch root (binds N)."""
    return hashlib.sha256(SCHEME_TAG + bytes([len(digests)]) + tree_root(digests)).digest()


def root_field(root: bytes) -> int:
    # 2**253 - 1 < BN254 r, so the masked value is always a canonical Fr
    return int.from_bytes(root, "big") & ((1 << ROOT_BITS) - 1)


def fr_le(value: int) -> bytes:
    if not 0 <= value < BN254_R:
        raise ValueError("not a canonical BN254 Fr")
    return value.to_bytes(32, "little")


def merkle_path(digests: Sequence[bytes], index: int) -> list[str]:
    """Sibling hashes (leaf level first) for slot index. Informational: the circuit recomputes the whole tree."""
    level = _leaves(digests)
    path = []
    while len(level) > 1:
        path.append(level[index ^ 1].hex())
        level = [node_hash(level[i], level[i + 1]) for i in range(0, len(level), 2)]
        index //= 2
    return path


def fixture_receipts() -> list[dict[str, Any]]:
    """The two real signed fixture receipts in the repo, each verified with the existing verifier first.

    Only public material is read: the receipts, the response bodies and the request metadata. The
    fixture signing key file is never opened; the verifying pubkey is the receipt's key_id, which the
    fixture README states equals the fixture pubkey. Production use must pin the gateway's published key.
    """
    fx = REPO / "tests" / "fixtures" / "kasgate-receipt-v1"
    onchain = json.loads((fx / "receipt.json").read_text())
    verify_receipt(onchain, (fx / "body").read_bytes(), onchain["key_id"])

    meta = json.loads((fx / "meta.json").read_text())
    vec = json.loads((REPO / "packages" / "js-client" / "tests" / "channel-receipt.vector.json").read_text())
    channel = vec["receipt"]
    verify_receipt(
        channel,
        vec["body_utf8"].encode("utf-8"),
        channel["key_id"],
        channel_id=channel["channel_id"],
        sequence=channel["sequence"],
        settled_sompi=channel["settled_sompi"],
        request_method=meta["method"],
        request_target=meta["target"],
        request_body=meta["request_body"].encode("utf-8"),
    )
    return [
        {
            "label": "fixture:onchain (tests/fixtures/kasgate-receipt-v1/receipt.json)",
            "receipt": onchain,
            "pinned_digest": vec["onchain_canonical_jcs_sha256"],
        },
        {
            "label": "fixture:channel (packages/js-client/tests/channel-receipt.vector.json)",
            "receipt": channel,
            "pinned_digest": vec["channel_canonical_jcs_sha256"],
        },
    ]


def synthetic_digest(i: int) -> bytes:
    """Filler digests for the N=8 case. They are NOT receipts (no receipt behind them)."""
    return hashlib.sha256(b"kasgate-zk-receipts-v1/synthetic/" + str(i).encode()).digest()


def build_vectors() -> dict[str, Any]:
    real = []
    for fx in fixture_receipts():
        d = receipt_digest(fx["receipt"])
        if d.hex() != fx["pinned_digest"]:
            raise AssertionError(f"digest mismatch for {fx['label']}")
        real.append((fx["label"], d))
    synth = [(f"synthetic:{i} (not a receipt)", synthetic_digest(i)) for i in range(6)]
    cases = {"n1_onchain": real[:1], "n2_fixtures": real, "n8_mixed": real + synth}
    out: dict[str, Any] = {
        "comment": "Generated by research/zk-receipts/zk_receipts.py. The two real digests are SHA-256 of the JCS "
        "signed bytes of the committed fixture receipts and equal the pinned *_canonical_jcs_sha256 "
        "values in packages/js-client/tests/channel-receipt.vector.json. Synthetic digests are filler.",
        "empty_leaf": EMPTY_LEAF.hex(),
        "cases": {},
    }
    for name, items in cases.items():
        ds = [d for _, d in items]
        r = batch_root(ds)
        fe = root_field(r)
        out["cases"][name] = {
            "n": len(ds),
            "labels": [label for label, _ in items],
            "digests": [d.hex() for d in ds],
            "tree_root": tree_root(ds).hex(),
            "batch_root": r.hex(),
            "root_fe": str(fe),
            "public_inputs_fr_le": [fr_le(fe).hex(), fr_le(len(ds)).hex()],
            "merkle_path_slot0": merkle_path(ds, 0),
        }
    return out


VECTORS_PATH = HERE / "vectors.json"


def main() -> int:
    text = json.dumps(build_vectors(), indent=2) + "\n"
    if "--check" in sys.argv:
        if VECTORS_PATH.read_text() != text:
            print("vectors.json is stale; run python zk_receipts.py", file=sys.stderr)
            return 1
        print("vectors.json up to date")
        return 0
    VECTORS_PATH.write_text(text)
    print(f"wrote {VECTORS_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
