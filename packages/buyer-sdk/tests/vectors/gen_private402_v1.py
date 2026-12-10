"""Deterministic kasgate-private-402-v1 test vectors, built from the CONTRACTS rules with raw primitives only.

This generator deliberately does not import kasgate_client: it re-derives every value (X25519, HKDF-SHA256,
ChaCha20-Poly1305, AAD, envelope JSON) straight from docs/CONTRACTS.md so the SDK tests, and the JS SDK (PR 5), can
check their own implementation against independent bytes. Every key and nonce is a throwaway value derived from a
public label; none of them is, or may ever become, a real key.

Regenerate with:  python tests/vectors/gen_private402_v1.py > tests/vectors/private402_v1.json
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

LABEL = "kasgate-private-402-v1 public test vector"


def seed(name: str, size: int = 32) -> bytes:
    return hashlib.sha256(f"{LABEL} {name}".encode()).digest()[:size]


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def pub(secret: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(secret).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def dh(secret: bytes, peer: bytes) -> bytes:
    out = X25519PrivateKey.from_private_bytes(secret).exchange(X25519PublicKey.from_public_bytes(peer))
    assert out != bytes(32)
    return out


def hkdf(ikm: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(ikm)


def compact(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def normalize(target: str) -> str:
    return target[:-1] if target.endswith("?") and target.count("?") == 1 else target


SELLER_SK = seed("seller x25519 private key")
SELLER_PK = pub(SELLER_SK)
KID = hashlib.sha256(SELLER_PK).hexdigest()[:16]


def envelope(kid: str, epk: bytes, nonce: bytes, ct: bytes) -> bytes:
    return compact({"v": 1, "kid": kid, "epk": b64u(epk), "n": b64u(nonce), "ct": b64u(ct)})


def inner(content_type: str | None, body: bytes, upstream_status: str | None = None) -> bytes:
    h: dict[str, str] = {}
    if content_type is not None:
        h["content-type"] = content_type
    if upstream_status is not None:
        h["upstream-status"] = upstream_status
    return compact({"h": h, "b": b64u(body)})


def seal_request(name: str, method: str, target: str, plaintext: bytes) -> dict[str, Any]:
    esk = seed(f"{name} buyer esk")
    epk = pub(esk)
    nonce = seed(f"{name} request nonce", 12)
    shared = dh(esk, SELLER_PK)
    salt = epk + SELLER_PK
    key = hkdf(shared, salt, b"kasgate-private-402-v1 req")
    aad = "\n".join(["kasgate-private-402-v1", "req", method.upper(), normalize(target), KID]).encode()
    ct = ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)
    env = envelope(KID, epk, nonce, ct)
    assert dh(SELLER_SK, epk) == shared
    return {
        "esk": esk.hex(),
        "epk": epk.hex(),
        "nonce": nonce.hex(),
        "plaintext": plaintext.decode("utf-8"),
        "shared": shared.hex(),
        "hkdf_salt": salt.hex(),
        "hkdf_info": "kasgate-private-402-v1 req",
        "key": key.hex(),
        "aad": aad.decode("utf-8"),
        "ct": ct.hex(),
        "envelope": env.decode("ascii"),
        "envelope_sha256": hashlib.sha256(env).hexdigest(),
    }


def seal_response(
    name: str, method: str, target: str, req: dict[str, Any], status: int, plaintext: bytes
) -> dict[str, Any]:
    rsk = seed(f"{name} seller rsk")
    rpk = pub(rsk)
    epk = bytes.fromhex(req["epk"])
    esk = bytes.fromhex(req["esk"])
    nonce = seed(f"{name} response nonce", 12)
    dh_ee = dh(rsk, epk)
    dh_se = dh(SELLER_SK, epk)
    assert dh(esk, rpk) == dh_ee and dh(esk, SELLER_PK) == dh_se
    salt = rpk + epk + SELLER_PK
    key = hkdf(dh_ee + dh_se, salt, b"kasgate-private-402-v1 resp")
    aad = "\n".join(
        [
            "kasgate-private-402-v1",
            "resp",
            method.upper(),
            normalize(target),
            KID,
            str(status),
            req["envelope_sha256"],
        ]
    ).encode()
    ct = ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)
    env = envelope(KID, rpk, nonce, ct)
    return {
        "status": status,
        "rsk": rsk.hex(),
        "rpk": rpk.hex(),
        "nonce": nonce.hex(),
        "plaintext": plaintext.decode("utf-8"),
        "dh_ee": dh_ee.hex(),
        "dh_se": dh_se.hex(),
        "hkdf_ikm": (dh_ee + dh_se).hex(),
        "hkdf_salt": salt.hex(),
        "hkdf_info": "kasgate-private-402-v1 resp",
        "key": key.hex(),
        "aad": aad.decode("utf-8"),
        "ct": ct.hex(),
        "envelope": env.decode("ascii"),
        "envelope_sha256": hashlib.sha256(env).hexdigest(),
    }


def request_sha256(method: str, target: str, raw_body: bytes) -> str:
    body = hashlib.sha256(raw_body).hexdigest()
    return hashlib.sha256(f"{method.upper()}\n{normalize(target)}\n{body}".encode()).hexdigest()


CASES: list[dict[str, Any]] = [
    {
        "name": "post_json_with_query",
        "method": "POST",
        "target": "/p/vector-private/search?q=kaspa",
        "request": {"content_type": "application/json", "body": b'{"q":"kaspa"}'},
        "response": {"status": 200, "content_type": "application/json", "body": b'{"answer":42}'},
    },
    {
        "name": "get_no_body_trailing_question_mark",
        "method": "GET",
        "target": "/p/vector-private?",
        "request": {"content_type": None, "body": b""},
        "response": {"status": 200, "content_type": "text/plain; charset=utf-8", "body": "h\u00e9llo".encode()},
    },
    {
        "name": "delete_upstream_204",
        "method": "DELETE",
        "target": "/p/vector-private/items/7",
        "request": {"content_type": None, "body": b""},
        "response": {"status": 200, "content_type": None, "body": b"", "upstream_status": "204"},
    },
    {
        "name": "seller_error_private_envelope_invalid",
        "method": "PUT",
        "target": "/p/vector-private/items/7",
        "request": {"content_type": "application/octet-stream", "body": bytes(range(16))},
        "response": {
            "status": 400,
            "content_type": "application/json",
            "body": b'{"error":"private_envelope_invalid","message":"the request envelope is invalid"}',
        },
    },
]


def build_cases() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for case in CASES:
        method, target = case["method"], case["target"]
        rq, rs = case["request"], case["response"]
        req = seal_request(case["name"], method, target, inner(rq["content_type"], rq["body"]))
        resp = seal_response(
            case["name"],
            method,
            target,
            req,
            rs["status"],
            inner(rs["content_type"], rs["body"], rs.get("upstream_status")),
        )
        out.append(
            {
                "name": case["name"],
                "method": method,
                "target": target,
                "normalized_target": normalize(target),
                "request_content_type": rq["content_type"],
                "request_body_hex": rq["body"].hex(),
                "response_content_type": rs["content_type"],
                "response_body_hex": rs["body"].hex(),
                "response_upstream_status": rs.get("upstream_status"),
                "request": req,
                "response": resp,
                "receipt_request_sha256": request_sha256(method, target, req["envelope"].encode()),
                "receipt_response_sha256": resp["envelope_sha256"],
            }
        )
    return out


def _edit(env: str, **changes: Any) -> str:
    obj = json.loads(env)
    for key, value in changes.items():
        if value is _DROP:
            obj.pop(key)
        else:
            obj[key] = value
    return compact(obj).decode("ascii")


_DROP = object()


def _flip_last(b64: str) -> str:
    raw = bytearray(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
    raw[-1] ^= 0x01
    return b64u(bytes(raw))


_B64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def _set_unused_bit(b64: str) -> str:
    """A 32-byte value is 43 chars with 2 unused trailing bits; set the lowest one (non-canonical encoding)."""
    index = _B64URL.index(b64[-1])
    assert index & 0b11 == 0
    return b64[:-1] + _B64URL[index | 1]


def _seal_custom_request(name: str, method: str, target: str, plaintext: bytes) -> str:
    return seal_request(name, method, target, plaintext)["envelope"]


def build_negative(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    post, get = cases[0], cases[1]
    req_env = post["request"]["envelope"]
    resp_env = post["response"]["envelope"]
    req_obj = json.loads(req_env)
    other_kid = hashlib.sha256(b"not the seller").hexdigest()[:16]
    low_order = "0100000000000000000000000000000000000000000000000000000000000000"
    neg: list[dict[str, Any]] = []

    def request(
        name: str,
        envelope_text: str,
        reason: str,
        *,
        method: str = post["method"],
        target: str = post["target"],
        gateway_shape_ok: bool,
    ) -> None:
        neg.append(
            {
                "name": name,
                "kind": "request",
                "method": method,
                "target": target,
                "envelope": envelope_text,
                "gateway_shape_ok": gateway_shape_ok,
                "reason": reason,
            }
        )

    def response(
        name: str,
        envelope_text: str,
        reason: str,
        *,
        status: int = 200,
        request_case: str = post["name"],
        request_envelope: str | None = None,
    ) -> None:
        neg.append(
            {
                "name": name,
                "kind": "response",
                "request_case": request_case,
                "request_envelope": request_envelope,
                "status": status,
                "envelope": envelope_text,
                "reason": reason,
            }
        )

    request(
        "request_ct_tampered", _edit(req_env, ct=_flip_last(req_obj["ct"])), "AEAD tag fails", gateway_shape_ok=True
    )
    request(
        "request_nonce_tampered", _edit(req_env, n=_flip_last(req_obj["n"])), "AEAD tag fails", gateway_shape_ok=True
    )
    request("request_wrong_kid", _edit(req_env, kid=other_kid), "kid is not the seller's kid", gateway_shape_ok=False)
    request("request_method_mismatch", req_env, "AAD method differs", method="PATCH", gateway_shape_ok=True)
    request(
        "request_target_mismatch",
        req_env,
        "AAD target differs",
        target="/p/vector-private/search?q=other",
        gateway_shape_ok=True,
    )
    request(
        "request_unknown_field", _edit(req_env, x=1), "seller rejects unknown envelope fields", gateway_shape_ok=True
    )
    request(
        "request_all_zero_epk",
        _edit(req_env, epk=b64u(bytes(32))),
        "all-zero X25519 shared secret",
        gateway_shape_ok=True,
    )
    request(
        "request_low_order_epk",
        _edit(req_env, epk=b64u(bytes.fromhex(low_order))),
        "all-zero X25519 shared secret",
        gateway_shape_ok=True,
    )
    request("request_v_2", _edit(req_env, v=2), "v must be 1", gateway_shape_ok=False)
    request("request_v_true", _edit(req_env, v=True), "v must be the JSON number 1", gateway_shape_ok=False)
    request("request_v_string", _edit(req_env, v="1"), "v must be the JSON number 1", gateway_shape_ok=False)
    request("request_missing_ct", _edit(req_env, ct=_DROP), "ct is missing", gateway_shape_ok=False)
    request(
        "request_epk_padded",
        _edit(req_env, epk=req_obj["epk"] + "="),
        "base64url must not be padded",
        gateway_shape_ok=False,
    )
    request(
        "request_epk_std_alphabet",
        _edit(
            req_env,
            epk=req_obj["epk"].replace("-", "+").replace("_", "/")
            + ("+" if "-" not in req_obj["epk"] and "_" not in req_obj["epk"] else ""),
        ),
        "base64url alphabet only",
        gateway_shape_ok=False,
    )
    request(
        "request_epk_non_canonical",
        _edit(req_env, epk=_set_unused_bit(req_obj["epk"])),
        "non-canonical base64url (unused bits set)",
        gateway_shape_ok=False,
    )
    request("request_epk_31_bytes", _edit(req_env, epk=b64u(bytes(31))), "epk must be 32 bytes", gateway_shape_ok=False)
    request("request_nonce_11_bytes", _edit(req_env, n=b64u(bytes(11))), "n must be 12 bytes", gateway_shape_ok=False)
    request(
        "request_ct_15_bytes",
        _edit(req_env, ct=b64u(bytes(15))),
        "ct must be at least 16 bytes",
        gateway_shape_ok=False,
    )
    request("request_not_json", "not json", "envelope must be JSON", gateway_shape_ok=False)
    request("request_empty_body", "", "empty envelope", gateway_shape_ok=False)
    request(
        "request_bad_h_unknown_key",
        _seal_custom_request(
            "bad_h_unknown_key",
            post["method"],
            post["target"],
            compact({"h": {"content-type": "text/plain", "x-other": "1"}, "b": ""}),
        ),
        "h carries a key that is not allowed",
        gateway_shape_ok=True,
    )
    request(
        "request_bad_h_upstream_status",
        _seal_custom_request(
            "bad_h_upstream_status", post["method"], post["target"], compact({"h": {"upstream-status": "200"}, "b": ""})
        ),
        "upstream-status is allowed in responses only",
        gateway_shape_ok=True,
    )
    request(
        "request_bad_h_non_string",
        _seal_custom_request(
            "bad_h_non_string", post["method"], post["target"], compact({"h": {"content-type": 1}, "b": ""})
        ),
        "h values must be strings",
        gateway_shape_ok=True,
    )
    request(
        "request_bad_b_padded",
        _seal_custom_request("bad_b_padded", post["method"], post["target"], compact({"h": {}, "b": "AA=="})),
        "inner b must be base64url without padding",
        gateway_shape_ok=True,
    )
    resp_obj = json.loads(resp_env)
    response("response_ct_tampered", _edit(resp_env, ct=_flip_last(resp_obj["ct"])), "AEAD tag fails")
    response("response_status_mismatch", resp_env, "AAD status differs", status=201)
    response("response_kid_mismatch", _edit(resp_env, kid=other_kid), "response kid must echo the request kid")
    response("response_all_zero_rpk", _edit(resp_env, epk=b64u(bytes(32))), "all-zero X25519 shared secret")
    response("response_unknown_field", _edit(resp_env, x=1), "unknown envelope fields")
    response(
        "response_replayed_for_new_request",
        resp_env,
        "a response is bound to the exact request envelope bytes",
        request_envelope=seal_request(
            "replay new request", post["method"], post["target"], post["request"]["plaintext"].encode()
        )["envelope"],
    )
    response("response_for_other_case", get["response"]["envelope"], "response of another request")
    return neg


def build_metadata() -> list[dict[str, Any]]:
    other = pub(seed("other seller x25519 private key"))
    return [
        {"name": "valid", "private402": {"v": 1, "pubkey": SELLER_PK.hex(), "kid": KID}, "valid": True},
        {
            "name": "kid_over_hex_string",
            "private402": {
                "v": 1,
                "pubkey": SELLER_PK.hex(),
                "kid": hashlib.sha256(SELLER_PK.hex().encode()).hexdigest()[:16],
            },
            "valid": False,
        },
        {
            "name": "kid_of_other_key",
            "private402": {"v": 1, "pubkey": SELLER_PK.hex(), "kid": hashlib.sha256(other).hexdigest()[:16]},
            "valid": False,
        },
        {
            "name": "uppercase_pubkey",
            "private402": {"v": 1, "pubkey": SELLER_PK.hex().upper(), "kid": KID},
            "valid": False,
        },
        {"name": "pubkey_31_bytes", "private402": {"v": 1, "pubkey": SELLER_PK.hex()[:62], "kid": KID}, "valid": False},
        {"name": "v_2", "private402": {"v": 2, "pubkey": SELLER_PK.hex(), "kid": KID}, "valid": False},
        {"name": "null", "private402": None, "valid": False},
    ]


def build() -> dict[str, Any]:
    cases = build_cases()
    return {
        "scheme": "kasgate-private-402-v1",
        "comment": (
            "Deterministic throwaway vectors from docs/CONTRACTS.md (kasgate-private-402-v1). Testnet only; "
            "never use these keys. X25519 private keys are raw 32-byte scalars before RFC 7748 clamping. Envelope and "
            "inner JSON are compact with keys in the order shown; receivers must accept any key order. "
            "Generated by tests/vectors/gen_private402_v1.py without the SDK."
        ),
        "seller": {"sk": SELLER_SK.hex(), "pubkey": SELLER_PK.hex(), "kid": KID},
        "cases": cases,
        "negative": build_negative(cases),
        "metadata": build_metadata(),
    }


def render() -> str:
    return json.dumps(build(), indent=2, ensure_ascii=True) + "\n"


if __name__ == "__main__":
    sys.stdout.write(render())
