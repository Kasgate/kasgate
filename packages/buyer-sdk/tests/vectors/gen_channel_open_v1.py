"""Generate `channel_open_v1.json`: shared test vectors for the signed `POST /v1/channels` registration (`buyer_sig`).

The gateway and every SDK must reproduce `message_hex`, `digest` and verify `signature` for these inputs. The signature is
deterministic (BIP-340 with all-zero `aux_rand`, pure-Python reference implementation below, independent of the kaspa
SDK); the production SDK signs with random aux data, so its signatures differ but verify the same way.

Run from packages/buyer-sdk:

    python tests/vectors/gen_channel_open_v1.py           # rewrite channel_open_v1.json
    python tests/vectors/gen_channel_open_v1.py --check   # exit 1 when the file differs

Format (kasgate-channel-open-v1):

* digest  = SHA256(SHA256(tag) || SHA256(tag) || message), tag = "KasGate-Channel-Open-v1" (same construction as the voucher digest)
* message = the following lines joined by LF, no trailing LF:
  "kasgate-channel-open-v1", "testnet-10", slug, funding_txid, output_index (decimal), buyer_pubkey,
  capacity_sompi (decimal), merchant_pubkey (64 lowercase hex exactly as the request sends it, or an empty line)
* buyer_sig = BIP-340 Schnorr signature of the 32-byte digest, 128 lowercase hex characters
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

VECTOR_PATH = Path(__file__).with_name("channel_open_v1.json")

# Public test keys of the repo test suite (never used with funds).
BUYER_KEY = "b7e151628aed2a6abf7158809cf4f3c762e7160f38b4da56a784d9045190cfef"
MERCHANT_KEY = "c7e151628aed2a6abf7158809cf4f3c762e7160f38b4da56a784d9045190cfef"
TAG = "KasGate-Channel-Open-v1"
DOMAIN = "kasgate-channel-open-v1"
NETWORK = "testnet-10"
AUX_RAND = bytes(32)

# --------------------------------------------------------------- BIP-340 reference (bips/bip-0340/reference.py)

P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (
    0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798,
    0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8,
)
Point = tuple[int, int] | None


def _add(p1: Point, p2: Point) -> Point:
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    if p1[0] == p2[0] and p1[1] != p2[1]:
        return None
    if p1 == p2:
        lam = (3 * p1[0] * p1[0] * pow(2 * p1[1], P - 2, P)) % P
    else:
        lam = ((p2[1] - p1[1]) * pow(p2[0] - p1[0], P - 2, P)) % P
    x3 = (lam * lam - p1[0] - p2[0]) % P
    return x3, (lam * (p1[0] - x3) - p1[1]) % P


def _mul(point: Point, k: int) -> Point:
    result: Point = None
    for i in range(256):
        if (k >> i) & 1:
            result = _add(result, point)
        point = _add(point, point)
    return result


def _tagged(tag: str, data: bytes) -> bytes:
    th = hashlib.sha256(tag.encode()).digest()
    return hashlib.sha256(th + th + data).digest()


def _lift_x(x: int) -> Point:
    if x >= P:
        return None
    y_sq = (pow(x, 3, P) + 7) % P
    y = pow(y_sq, (P + 1) // 4, P)
    if pow(y, 2, P) != y_sq:
        return None
    return x, y if y & 1 == 0 else P - y


def xonly_pubkey(seckey: bytes) -> bytes:
    d = int.from_bytes(seckey, "big")
    point = _mul(G, d)
    assert point is not None
    return point[0].to_bytes(32, "big")


def schnorr_sign(msg: bytes, seckey: bytes, aux_rand: bytes) -> bytes:
    d0 = int.from_bytes(seckey, "big")
    point = _mul(G, d0)
    assert point is not None
    d = d0 if point[1] % 2 == 0 else N - d0
    t = (d ^ int.from_bytes(_tagged("BIP0340/aux", aux_rand), "big")).to_bytes(
        32, "big"
    )
    k0 = (
        int.from_bytes(
            _tagged("BIP0340/nonce", t + point[0].to_bytes(32, "big") + msg), "big"
        )
        % N
    )
    r_point = _mul(G, k0)
    assert r_point is not None and k0 != 0
    k = k0 if r_point[1] % 2 == 0 else N - k0
    e = (
        int.from_bytes(
            _tagged(
                "BIP0340/challenge",
                r_point[0].to_bytes(32, "big") + point[0].to_bytes(32, "big") + msg,
            ),
            "big",
        )
        % N
    )
    return r_point[0].to_bytes(32, "big") + ((k + e * d) % N).to_bytes(32, "big")


def schnorr_verify(msg: bytes, pubkey: bytes, sig: bytes) -> bool:
    if len(msg) != 32 or len(pubkey) != 32 or len(sig) != 64:
        return False
    point = _lift_x(int.from_bytes(pubkey, "big"))
    r = int.from_bytes(sig[:32], "big")
    s = int.from_bytes(sig[32:], "big")
    if point is None or r >= P or s >= N:
        return False
    e = int.from_bytes(_tagged("BIP0340/challenge", sig[:32] + pubkey + msg), "big") % N
    result = _add(_mul(G, s), _mul(point, N - e))
    return result is not None and result[1] % 2 == 0 and result[0] == r


# --------------------------------------------------------------- the open message


def open_message(fields: dict[str, Any]) -> bytes:
    lines = [
        DOMAIN,
        NETWORK,
        fields["slug"],
        fields["funding_txid"],
        str(fields["output_index"]),
        fields["buyer_pubkey"],
        str(fields["capacity_sompi"]),
        fields.get("merchant_pubkey") or "",
    ]
    return "\n".join(lines).encode("ascii")


def open_digest(message: bytes) -> bytes:
    return _tagged(TAG, message)


def build() -> dict[str, Any]:
    buyer_pub = xonly_pubkey(bytes.fromhex(BUYER_KEY)).hex()
    merchant_pub = xonly_pubkey(bytes.fromhex(MERCHANT_KEY)).hex()
    common: dict[str, Any] = {
        "slug": "kaspa-network",
        "funding_txid": hashlib.sha256(
            b"kasgate-channel-open-v1 vector funding"
        ).hexdigest(),
        "output_index": 1,
        "buyer_pubkey": buyer_pub,
        "capacity_sompi": 500_000_000,
    }
    cases: list[tuple[str, dict[str, Any]]] = [
        ("without-merchant-pubkey", dict(common)),
        ("with-merchant-pubkey", {**common, "merchant_pubkey": merchant_pub}),
        (
            "output-index-zero-without-merchant-pubkey",
            {
                **common,
                "slug": "demo-seller",
                "output_index": 0,
                "capacity_sompi": 1_234_567_890,
            },
        ),
    ]
    out_cases = []
    for name, fields in cases:
        message = open_message(fields)
        digest = open_digest(message)
        signature = schnorr_sign(digest, bytes.fromhex(BUYER_KEY), AUX_RAND)
        assert schnorr_verify(digest, bytes.fromhex(buyer_pub), signature)
        out_cases.append(
            {
                "name": name,
                "request_fields": fields,
                "message_utf8": message.decode("ascii"),
                "message_hex": message.hex(),
                "digest": digest.hex(),
                "signature": signature.hex(),
            }
        )
    return {
        "description": "kasgate-channel-open-v1: buyer_sig of POST /v1/channels. digest = SHA256(SHA256(tag)||SHA256(tag)||message); "
        "message = LF-joined lines (no trailing LF): domain, network, slug, funding_txid, output_index, buyer_pubkey, "
        "capacity_sompi, merchant_pubkey (empty line when the request carries none); signature = BIP-340 over the digest "
        "(deterministic here: aux_rand all zero)",
        "tag": TAG,
        "tag_hash": hashlib.sha256(TAG.encode()).hexdigest(),
        "domain_line": DOMAIN,
        "network_line": NETWORK,
        "aux_rand": AUX_RAND.hex(),
        "buyer_private_key": BUYER_KEY,
        "buyer_pubkey": buyer_pub,
        "merchant_private_key": MERCHANT_KEY,
        "merchant_pubkey": merchant_pub,
        "cases": out_cases,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    text = json.dumps(build(), indent=2, sort_keys=True) + "\n"
    if args.check:
        if not VECTOR_PATH.exists() or json.loads(
            VECTOR_PATH.read_text()
        ) != json.loads(text):
            print(
                f"{VECTOR_PATH.name} is stale; run gen_channel_open_v1.py",
                file=sys.stderr,
            )
            return 1
        return 0
    VECTOR_PATH.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
