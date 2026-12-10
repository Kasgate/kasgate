"""kasgate-private-402-v1 envelope, KDF, AAD and inner-message rules, plus the shared cross-implementation vectors."""

from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from kasgate_client import Private402Info, PrivateEnvelopeInvalid, PrivateKeyMismatch, compute_kid, request_sha256
from kasgate_client.private402 import (
    InnerMessage,
    SealedRequest,
    b64url_decode,
    b64url_encode,
    decode_inner,
    derive_request_key,
    derive_response_key,
    open_request,
    open_response,
    parse_envelope,
    parse_private402,
    public_bytes,
    request_aad,
    response_aad,
    seal_request,
    seal_response,
    x25519,
)

VECTORS_DIR = Path(__file__).resolve().parent / "vectors"
VECTORS = json.loads((VECTORS_DIR / "private402_v1.json").read_text())
SELLER = X25519PrivateKey.from_private_bytes(bytes.fromhex(VECTORS["seller"]["sk"]))
SELLER_INFO = Private402Info(v=1, pubkey=VECTORS["seller"]["pubkey"], kid=VECTORS["seller"]["kid"])
CASES = {case["name"]: case for case in VECTORS["cases"]}


def _key(hex_value: str) -> X25519PrivateKey:
    return X25519PrivateKey.from_private_bytes(bytes.fromhex(hex_value))


def _sealed_from_vector(case: dict[str, Any]) -> SealedRequest:
    """Rebuild the buyer's sealed state for a vector (the throwaway esk and nonce are part of the vector)."""
    return seal_request(
        SELLER_INFO,
        case["method"],
        case["target"],
        InnerMessage(body=bytes.fromhex(case["request_body_hex"]), content_type=case["request_content_type"]),
        ephemeral_key=_key(case["request"]["esk"]),
        nonce=bytes.fromhex(case["request"]["nonce"]),
    )


# ------------------------------------------------------------------ vectors


def test_vectors_file_is_reproducible_from_the_contract_generator() -> None:
    spec = importlib.util.spec_from_file_location("gen_private402_v1", VECTORS_DIR / "gen_private402_v1.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.render() == (VECTORS_DIR / "private402_v1.json").read_text()


def test_seller_key_and_kid() -> None:
    assert public_bytes(SELLER).hex() == VECTORS["seller"]["pubkey"]
    assert compute_kid(bytes.fromhex(VECTORS["seller"]["pubkey"])) == VECTORS["seller"]["kid"]


@pytest.mark.parametrize("name", sorted(CASES))
def test_sdk_reproduces_vector_bytes(name: str) -> None:
    case = CASES[name]
    req, resp = case["request"], case["response"]
    sealed = _sealed_from_vector(case)
    assert sealed.envelope.decode() == req["envelope"]
    assert sealed.target == case["normalized_target"]
    assert request_aad(case["method"], case["target"], SELLER_INFO.kid).decode() == req["aad"]
    shared = x25519(_key(req["esk"]), SELLER_INFO.pubkey_bytes)
    assert shared.hex() == req["shared"]
    epk = bytes.fromhex(req["epk"])
    assert derive_request_key(shared, epk, SELLER_INFO.pubkey_bytes).hex() == req["key"]

    opened = open_request(SELLER, case["method"], case["target"], req["envelope"].encode())
    assert opened.message.body.hex() == case["request_body_hex"]
    assert opened.message.content_type == case["request_content_type"]

    message = InnerMessage(
        body=bytes.fromhex(case["response_body_hex"]),
        content_type=case["response_content_type"],
        upstream_status=None if case["response_upstream_status"] is None else int(case["response_upstream_status"]),
    )
    assert message.to_bytes(response=True).decode() == resp["plaintext"]
    envelope = seal_response(
        SELLER,
        opened.reply,
        resp["status"],
        message,
        ephemeral_key=_key(resp["rsk"]),
        nonce=bytes.fromhex(resp["nonce"]),
    )
    assert envelope.decode() == resp["envelope"]
    assert (
        response_aad(case["method"], case["target"], SELLER_INFO.kid, resp["status"], req["envelope"].encode()).decode()
        == resp["aad"]
    )
    rpk = bytes.fromhex(resp["rpk"])
    dh_ee, dh_se = bytes.fromhex(resp["dh_ee"]), bytes.fromhex(resp["dh_se"])
    assert derive_response_key(dh_ee, dh_se, rpk, epk, SELLER_INFO.pubkey_bytes).hex() == resp["key"]

    decrypted = open_response(sealed, resp["status"], resp["envelope"].encode())
    assert decrypted == message
    assert request_sha256(case["method"], case["target"], req["envelope"].encode()) == case["receipt_request_sha256"]


@pytest.mark.parametrize("vector", [v for v in VECTORS["negative"] if v["kind"] == "request"], ids=lambda v: v["name"])
def test_negative_request_vectors_are_rejected_by_the_seller(vector: dict[str, Any]) -> None:
    with pytest.raises(PrivateEnvelopeInvalid):
        open_request(SELLER, vector["method"], vector["target"], vector["envelope"].encode())


@pytest.mark.parametrize("vector", [v for v in VECTORS["negative"] if v["kind"] == "request"], ids=lambda v: v["name"])
def test_negative_request_vectors_gateway_shape_flag(vector: dict[str, Any]) -> None:
    """`gateway_shape_ok` marks the cases only the seller can catch (the gateway check ignores unknown fields)."""
    try:
        envelope = parse_envelope(vector["envelope"].encode(), allow_unknown_fields=True)
        shape_ok = envelope.kid == SELLER_INFO.kid
    except PrivateEnvelopeInvalid:
        shape_ok = False
    assert shape_ok is vector["gateway_shape_ok"]


@pytest.mark.parametrize("vector", [v for v in VECTORS["negative"] if v["kind"] == "response"], ids=lambda v: v["name"])
def test_negative_response_vectors_are_rejected_by_the_buyer(vector: dict[str, Any]) -> None:
    case = CASES[vector["request_case"]]
    sealed = _sealed_from_vector(case)
    if vector["request_envelope"] is not None:
        sealed = SealedRequest(
            envelope=vector["request_envelope"].encode(),
            method=sealed.method,
            target=sealed.target,
            kid=sealed.kid,
            seller_pub=sealed.seller_pub,
            _esk=sealed._esk,
        )
    with pytest.raises(PrivateEnvelopeInvalid):
        open_response(sealed, vector["status"], vector["envelope"].encode())


@pytest.mark.parametrize("vector", VECTORS["metadata"], ids=lambda v: v["name"])
def test_metadata_vectors(vector: dict[str, Any]) -> None:
    if vector["valid"]:
        assert parse_private402(vector["private402"], source="test") == SELLER_INFO
    else:
        with pytest.raises(PrivateKeyMismatch):
            parse_private402(vector["private402"], source="test")


# ------------------------------------------------------------------ fresh-key round trips and negative cases


@pytest.fixture
def seller() -> X25519PrivateKey:
    return X25519PrivateKey.generate()


def _info(key: X25519PrivateKey) -> Private402Info:
    return Private402Info.from_pubkey(public_bytes(key))


def _round(
    seller: X25519PrivateKey, method: str = "POST", target: str = "/p/x/y?z=1", body: bytes = b"hi"
) -> tuple[SealedRequest, bytes]:
    sealed = seal_request(_info(seller), method, target, InnerMessage(body=body, content_type="text/plain"))
    opened = open_request(seller, method, target, sealed.envelope)
    assert opened.message.body == body
    response = seal_response(seller, opened.reply, 200, InnerMessage(body=b"ok", content_type="text/plain"))
    return sealed, response


def test_round_trip_fresh_keys_and_nonces(seller: X25519PrivateKey) -> None:
    a, ra = _round(seller)
    b, rb = _round(seller)
    assert a.envelope != b.envelope and ra != rb
    assert parse_envelope(a.envelope).epk != parse_envelope(b.envelope).epk
    assert open_response(a, 200, ra).body == b"ok"
    with pytest.raises(PrivateEnvelopeInvalid):
        open_response(b, 200, ra)  # replaying an old response against a new request
    with pytest.raises(PrivateEnvelopeInvalid):
        open_response(a, 201, ra)


def test_large_body_round_trip(seller: X25519PrivateKey) -> None:
    body = bytes(range(256)) * 4096
    sealed, response = _round(seller, body=body)
    assert open_response(sealed, 200, response).body == b"ok"


@pytest.mark.parametrize(
    ("method", "target"),
    [("GET", "/p/x/y?z=1"), ("POST", "/p/x/y?z=2"), ("POST", "/p/x/y"), ("POST", "/p/x/Y?z=1")],
)
def test_request_aad_binds_method_and_target(seller: X25519PrivateKey, method: str, target: str) -> None:
    sealed = seal_request(_info(seller), "POST", "/p/x/y?z=1", InnerMessage(body=b"a"))
    with pytest.raises(PrivateEnvelopeInvalid):
        open_request(seller, method, target, sealed.envelope)


def test_trailing_bare_question_mark_is_normalized(seller: X25519PrivateKey) -> None:
    sealed = seal_request(_info(seller), "get", "/p/x?", InnerMessage(body=b""))
    assert sealed.target == "/p/x" and sealed.method == "GET"
    assert open_request(seller, "GET", "/p/x", sealed.envelope).message.body == b""


def test_response_aad_binds_method_target_kid(seller: X25519PrivateKey) -> None:
    sealed = seal_request(_info(seller), "POST", "/p/x", InnerMessage(body=b"a"))
    opened = open_request(seller, "POST", "/p/x", sealed.envelope)
    from dataclasses import replace

    for reply in (replace(opened.reply, method="PUT"), replace(opened.reply, target="/p/y")):
        envelope = seal_response(seller, reply, 200, InnerMessage(body=b"ok"))
        with pytest.raises(PrivateEnvelopeInvalid):
            open_response(sealed, 200, envelope)


def test_response_from_another_seller_key_fails(seller: X25519PrivateKey) -> None:
    impostor = X25519PrivateKey.generate()
    sealed = seal_request(_info(seller), "POST", "/p/x", InnerMessage(body=b"a"))
    opened = open_request(seller, "POST", "/p/x", sealed.envelope)
    forged = seal_response(impostor, opened.reply, 200, InnerMessage(body=b"forged"))
    with pytest.raises(PrivateEnvelopeInvalid):
        open_response(sealed, 200, forged)  # dh_se binds the response to the seller's private key


def test_wrong_kid_is_rejected_by_the_seller(seller: X25519PrivateKey) -> None:
    other = X25519PrivateKey.generate()
    sealed = seal_request(_info(other), "POST", "/p/x", InnerMessage(body=b"a"))
    with pytest.raises(PrivateEnvelopeInvalid) as info:
        open_request(seller, "POST", "/p/x", sealed.envelope)
    # a buyer that holds a different key could not open an encrypted error: the seller answers in plaintext
    assert getattr(info.value, "reply", "missing") is None


@pytest.mark.parametrize(
    "peer",
    [
        bytes(32),
        bytes([1]) + bytes(31),
        bytes.fromhex("e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800"),
    ],
)
def test_all_zero_dh_is_rejected(seller: X25519PrivateKey, peer: bytes) -> None:
    with pytest.raises(PrivateEnvelopeInvalid, match="all zero"):
        x25519(seller, peer)
    low = Private402Info.from_pubkey(peer)
    with pytest.raises(PrivateEnvelopeInvalid):
        seal_request(low, "POST", "/p/x", InnerMessage(body=b""))


def test_unknown_fields_seller_rejects_gateway_ignores(seller: X25519PrivateKey) -> None:
    sealed = seal_request(_info(seller), "POST", "/p/x", InnerMessage(body=b"a"))
    obj = json.loads(sealed.envelope)
    obj["extra"] = "x"
    raw = json.dumps(obj).encode()
    assert parse_envelope(raw, allow_unknown_fields=True).unknown_fields == ("extra",)
    with pytest.raises(PrivateEnvelopeInvalid):
        parse_envelope(raw)
    with pytest.raises(PrivateEnvelopeInvalid):
        open_request(seller, "POST", "/p/x", raw)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"v":1,"v":1,"kid":"0000000000000000","epk":"","n":"","ct":""}',
        b'{"v":NaN}',
        b"[1]",
        b"\xff",
        b'{"v":1.0,"kid":"0000000000000000","epk":"AA","n":"AA","ct":"AA"}',
    ],
)
def test_malformed_envelope_json(raw: bytes) -> None:
    with pytest.raises(PrivateEnvelopeInvalid):
        parse_envelope(raw)


@pytest.mark.parametrize("text", ["AA==", "A", "AB+/", "AB c", "AB\n", "AB=", 5, None, "AQ"[:1]])
def test_b64url_strict(text: Any) -> None:
    with pytest.raises(PrivateEnvelopeInvalid):
        b64url_decode(text)


def test_b64url_canonical_and_round_trip() -> None:
    for size in range(0, 40):
        data = bytes(range(size))
        assert b64url_decode(b64url_encode(data)) == data
        assert "=" not in b64url_encode(data)
    with pytest.raises(PrivateEnvelopeInvalid, match="canonical"):
        b64url_decode("AB")  # 'B' sets an unused bit: 'AA' is the canonical encoding of b"\x00"


@pytest.mark.parametrize(
    ("inner", "response"),
    [
        (b'{"h":{"x":"y"},"b":""}', True),
        (b'{"h":{"upstream-status":"200"},"b":""}', False),
        (b'{"h":{"upstream-status":"2000"},"b":""}', True),
        (b'{"h":{"upstream-status":"099"},"b":""}', True),
        (b'{"h":{"upstream-status":"99"},"b":""}', True),
        (b'{"h":{"upstream-status":"600"},"b":""}', True),
        (b'{"h":{"upstream-status":"+20"},"b":""}', True),
        (b'{"h":{"upstream-status":"200\\n"},"b":""}', True),
        (b'{"h":{"upstream-status":"\\u0662\\u0660\\u0660"},"b":""}', True),
        (b'{"h":{"upstream-status":200},"b":""}', True),
        (b'{"h":{"content-type":["a"]},"b":""}', True),
        (b'{"h":[],"b":""}', True),
        (b'{"h":{},"b":"AA=="}', True),
        (b'{"h":{},"b":"","x":1}', True),
        (b'{"h":{}}', True),
        (b'{"h":{"content-type":"a\\nb"},"b":""}', True),
    ],
)
def test_bad_inner_message(inner: bytes, response: bool) -> None:
    with pytest.raises(PrivateEnvelopeInvalid):
        decode_inner(inner, response=response)


@pytest.mark.parametrize("status", ["100", "205", "304", "599"])
def test_upstream_status_accepts_three_digits_100_to_599(status: str) -> None:
    raw = ('{"h":{"upstream-status":"' + status + '"},"b":""}').encode()
    assert decode_inner(raw, response=True).upstream_status == int(status)


def test_inner_message_accepts_any_key_order() -> None:
    message = decode_inner(b'{"b":"aGk","h":{"upstream-status":"204","content-type":"text/plain"}}', response=True)
    assert message == InnerMessage(body=b"hi", content_type="text/plain", upstream_status=204)


def test_bad_h_after_decryption_gets_an_encrypted_reply(seller: X25519PrivateKey) -> None:
    from kasgate_client.private402 import Envelope, _seal
    from kasgate_client.private402 import derive_request_key as drk

    esk = X25519PrivateKey.generate()
    epk = public_bytes(esk)
    seller_pub = public_bytes(seller)
    key = drk(x25519(esk, seller_pub), epk, seller_pub)
    kid = compute_kid(seller_pub)
    ct = _seal(key, bytes(12), b'{"h":{"x-forbidden":"1"},"b":""}', request_aad("POST", "/p/x", kid))
    raw = Envelope(kid=kid, epk=epk, nonce=bytes(12), ct=ct).to_bytes()
    with pytest.raises(PrivateEnvelopeInvalid) as info:
        open_request(seller, "POST", "/p/x", raw)
    assert getattr(info.value, "reply", None) is not None


def test_private402_info_checks() -> None:
    pub = public_bytes(X25519PrivateKey.generate())
    info = Private402Info.from_pubkey(pub)
    assert info.kid == compute_kid(pub) and len(info.kid) == 16
    for bad in (
        {"v": 1, "pubkey": pub.hex(), "kid": "0" * 16},
        {"v": True, "pubkey": pub.hex(), "kid": info.kid},
        {"v": "1", "pubkey": pub.hex(), "kid": info.kid},
        {"v": 1, "pubkey": pub.hex().upper(), "kid": info.kid},
        {"v": 1, "pubkey": pub.hex(), "kid": info.kid.upper()},
        {"v": 1, "pubkey": pub.hex()},
    ):
        with pytest.raises(PrivateKeyMismatch):
            parse_private402(bad, source="test")


def test_sealed_request_repr_hides_secrets(seller: X25519PrivateKey) -> None:
    sealed = seal_request(_info(seller), "POST", "/p/x", InnerMessage(body=b"top secret"))
    text = repr(sealed)
    assert "top secret" not in text and "_esk" not in text and "envelope" not in text
    assert "top secret" not in repr(InnerMessage(body=b"top secret"))


def test_head_and_options_cannot_be_sealed(seller: X25519PrivateKey) -> None:
    for method in ("HEAD", "OPTIONS"):
        with pytest.raises(PrivateEnvelopeInvalid):
            seal_request(_info(seller), method, "/p/x", InnerMessage(body=b""))


def test_vector_envelopes_are_base64url_without_padding() -> None:
    for case in VECTORS["cases"]:
        for side in ("request", "response"):
            env = json.loads(case[side]["envelope"])
            assert list(env) == ["v", "kid", "epk", "n", "ct"]
            for name in ("epk", "n", "ct"):
                assert "=" not in env[name]
                base64.urlsafe_b64decode(env[name] + "=" * (-len(env[name]) % 4))


def test_response_upstream_status_rule_on_the_seller_side() -> None:
    # upstream-status "402" may carry a body; any other value needs an empty b
    assert InnerMessage(body=b"x", upstream_status=402).to_bytes(response=True)
    for status in (100, 204, 205, 304, 599):
        assert InnerMessage(body=b"", upstream_status=status).to_bytes(response=True)
        with pytest.raises(PrivateEnvelopeInvalid):
            InnerMessage(body=b"x", upstream_status=status).to_bytes(response=True)
    for status in (99, 600, 0, 1000):
        with pytest.raises(PrivateEnvelopeInvalid):
            InnerMessage(body=b"", upstream_status=status).to_bytes(response=True)


def _raw_inner(upstream: int, body: bytes) -> type[InnerMessage]:
    class Raw(InnerMessage):
        def to_bytes(self, *, response: bool) -> bytes:
            h = json.dumps({"upstream-status": str(upstream)})
            return ('{"h":' + h + ',"b":"' + b64url_encode(body) + '"}').encode()

    return Raw


def test_open_response_accepts_upstream_status_only_on_outer_200(seller: X25519PrivateKey) -> None:
    info = _info(seller)
    for outer, upstream, body, ok in [
        (200, 204, b"", True),
        (200, 402, b"handler body", True),
        (201, 204, b"", False),
        (500, 402, b"handler body", False),
        (200, 204, b"x", False),
    ]:
        sealed = seal_request(info, "GET", "/p/x", InnerMessage(body=b""))
        opened = open_request(seller, "GET", "/p/x", sealed.envelope)
        raw = seal_response(seller, opened.reply, outer, _raw_inner(upstream, body)(body=b""))
        if ok:
            assert open_response(sealed, outer, raw).upstream_status == upstream
        else:
            with pytest.raises(PrivateEnvelopeInvalid):
                open_response(sealed, outer, raw)
