"""kasgate-channel-open-v1 test helper: sign a POST /v1/channels body the way the buyer SDKs do (PR #83).

Independent of `app.channel_gateway` on purpose (plain hashlib), so the gateway's own message and digest are checked
against a second implementation as well as against the shared vectors in `tests/fixtures/channel_open_v1.json`.
"""

import hashlib
from typing import Any, Final

from app.bip340 import sign_schnorr

OPEN_TAG: Final = b"KasGate-Channel-Open-v1"


def open_message(body: dict[str, Any], network: str = "testnet-10") -> bytes:
    merchant = body.get("merchant_pubkey")
    lines = [
        "kasgate-channel-open-v1",
        network,
        str(body["slug"]),
        str(body["funding_txid"]),
        str(body["output_index"]),
        str(body["buyer_pubkey"]),
        str(body["capacity_sompi"]),
        "" if merchant is None else str(merchant),
    ]
    return "\n".join(lines).encode("ascii")


def open_digest(body: dict[str, Any], network: str = "testnet-10") -> bytes:
    tag = hashlib.sha256(OPEN_TAG).digest()
    return hashlib.sha256(tag + tag + open_message(body, network)).digest()


def signed(body: dict[str, Any], secret: bytes, **extra: Any) -> dict[str, Any]:
    """`body` plus `buyer_sig` over exactly its fields (merchant_pubkey as present), then `extra` (unsigned fields
    such as expected_price_sompi)."""
    out = dict(body)
    out["buyer_sig"] = sign_schnorr(open_digest(body), secret, bytes(32)).hex()
    out.update(extra)
    return out
