"""Private 402 hook: the relay opens encrypted requests, kaspad sees plaintext, replies go sealed.

Keys are generated per test or come from the SDK's committed throwaway vectors.
"""

import json
import logging
import os
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from fastapi.testclient import TestClient
from private_buyer import Sealed, b64, inner, kid_of, open_response, raw_pub, seal
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from app import private402 as p4
from app.config import Settings
from app.main import create_app
from app.private_hook import Private402Hook
from app.wrpc import UpstreamTimeout

SECRET = secrets.token_urlsafe(32)
HASH = "ab" * 32
ADDR = "kaspatest:qqxyz" + "q" * 55
ENC = "application/kasgate-encrypted+json"
VECTORS = (
    Path(__file__).resolve().parents[4] / "packages/buyer-sdk/tests/vectors/private402_v1.json"
)


class FakeWrpc:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((method, params))
        if self.error:
            raise self.error
        if method == "getServerInfo":
            return {"isSynced": True, "networkId": "testnet-10", "serverVersion": "1.0.0"}
        if method == "getBlockDagInfo":
            return {"virtualDaaScore": 42}
        if method == "getUtxosByAddresses":
            return {"entries": [{"amount": 7}]}
        return {"ok": True, "echo": params}


@pytest.fixture
def key() -> p4.SellerKey:
    return p4.SellerKey(X25519PrivateKey.generate())


def relay(key: p4.SellerKey | None, **kw: Any) -> tuple[TestClient, FakeWrpc]:
    fake = FakeWrpc()
    s = Settings(origin_secret=SECRET, kaspad_wrpc_url="ws://kaspad:18210", **kw)
    return TestClient(create_app(s, fake, private_key=key)), fake


def headers(target: str | None, **extra: str) -> dict[str, str]:
    h = {"X-KasGate-Origin-Secret": SECRET, "X-KasGate-Encrypted": "1"}
    if target is not None:
        h["X-KasGate-Request-Target"] = target
    h.update(extra)
    return h


def call(c: TestClient, method: str, path: str, sealed: Sealed, **extra: str) -> Any:
    return c.request(method, path, content=sealed.envelope, headers=headers(sealed.target, **extra))


def opened(sealed: Sealed, r: Any) -> dict[str, Any]:
    assert r.headers["x-kasgate-encrypted"] == "1"
    assert r.headers["content-type"] == ENC
    return open_response(sealed, r.status_code, r.content)


# ------------------------------------------------------------------ round trips through the relay


def test_get_info_round_trip(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    s = seal(key.pubkey, "GET", "/p/node-private/v1/info?")
    r = call(c, "GET", "/v1/info", s)
    assert r.status_code == 200
    msg = opened(s, r)
    assert msg["h"] == {"content-type": "application/json"}
    assert json.loads(msg["body"]) == {
        "isSynced": True,
        "virtualDaaScore": 42,
        "networkId": "testnet-10",
        "version": "1.0.0",
    }
    assert sorted(m for m, _ in fake.calls) == ["getBlockDagInfo", "getServerInfo"]
    assert set(r.headers) <= {"content-type", "content-length", "x-kasgate-encrypted"}


def test_utxos_and_block_round_trip(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    s = seal(key.pubkey, "GET", f"/p/node-private/v1/utxos/{ADDR}")
    msg = opened(s, call(c, "GET", f"/v1/utxos/{ADDR}", s))
    assert json.loads(msg["body"]) == {"entries": [{"amount": 7}]}
    s = seal(key.pubkey, "GET", f"/p/node-private/v1/blocks/{HASH}")
    assert opened(s, call(c, "GET", f"/v1/blocks/{HASH}", s))["h"]["content-type"]
    assert fake.calls[0] == ("getUtxosByAddresses", {"addresses": [ADDR]})
    assert fake.calls[1] == ("getBlock", {"hash": HASH, "includeTransactions": True})


def test_tx_submit_node_sees_plaintext(key: p4.SellerKey) -> None:
    c, fake = relay(key, enable_tx_submit=True)
    tx = {"version": 0, "inputs": [], "outputs": []}
    s = seal(
        key.pubkey,
        "POST",
        "/p/node-private/v1/tx/submit",
        json.dumps(tx).encode(),
        "application/json",
    )
    r = call(c, "POST", "/v1/tx/submit", s)
    assert r.status_code == 200
    assert fake.calls == [("submitTransaction", {"transaction": tx, "allowOrphan": False})]
    assert json.loads(opened(s, r)["body"])["ok"] is True


def test_route_errors_are_encrypted(key: p4.SellerKey) -> None:
    c, fake = relay(key, enable_tx_submit=True, tx_submit_burst=10)
    s = seal(key.pubkey, "GET", "/p/n/v1/blocks/xyz")
    r = call(c, "GET", "/v1/blocks/xyz", s)
    assert r.status_code == 422 and json.loads(opened(s, r)["body"]) == {"error": "invalid_request"}
    s = seal(key.pubkey, "POST", "/p/n/v1/tx/submit", b"not json", "application/json")
    r = call(c, "POST", "/v1/tx/submit", s)
    assert r.status_code == 422 and json.loads(opened(s, r)["body"]) == {"error": "invalid_request"}
    big = b"{" + b" " * 102400 + b"}"
    s = seal(key.pubkey, "POST", "/p/n/v1/tx/submit", big, "application/json")
    r = call(c, "POST", "/v1/tx/submit", s)
    assert r.status_code == 413 and json.loads(opened(s, r)["body"]) == {"error": "body_too_large"}
    fake.error = UpstreamTimeout()
    s = seal(key.pubkey, "GET", "/p/n/v1/fee-estimate")
    r = call(c, "GET", "/v1/fee-estimate", s)
    assert r.status_code == 504 and json.loads(opened(s, r)["body"]) == {
        "error": "upstream_timeout"
    }


def test_route_exception_is_encrypted_500(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    fake.error = RuntimeError("node exploded with private detail")
    s = seal(key.pubkey, "GET", "/p/n/v1/fee-estimate")
    r = call(c, "GET", "/v1/fee-estimate", s)
    assert r.status_code == 500
    assert json.loads(opened(s, r)["body"]) == {"error": "internal_error"}
    assert b"private detail" not in r.content


def test_response_is_bound_to_request_and_status(key: p4.SellerKey) -> None:
    c, _ = relay(key)
    s = seal(key.pubkey, "GET", "/p/n/v1/info")
    r = call(c, "GET", "/v1/info", s)
    with pytest.raises(Exception):  # noqa: B017
        open_response(s, 201, r.content)
    other = seal(key.pubkey, "GET", "/p/n/v1/info")
    with pytest.raises(Exception):  # noqa: B017
        open_response(other, 200, r.content)


# ------------------------------------------------------------------ error cases


def test_missing_or_duplicate_target_is_plaintext_400(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    s = seal(key.pubkey, "GET", "/p/n/v1/info")
    r = c.request("GET", "/v1/info", content=s.envelope, headers=headers(None))
    assert (r.status_code, r.json()) == (400, {"error": "private_request_target_missing"})
    assert "x-kasgate-encrypted" not in r.headers
    dup = [(k, v) for k, v in headers(s.target).items()] + [("X-KasGate-Request-Target", "/x")]
    r = c.request("GET", "/v1/info", content=s.envelope, headers=dup)
    assert r.json() == {"error": "private_request_target_missing"}
    r = c.request("GET", "/v1/info", content=s.envelope, headers=headers("no-slash"))
    assert r.json() == {"error": "private_request_target_missing"}
    assert not fake.calls


def test_kid_mismatch_is_plaintext_400(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    other = raw_pub(X25519PrivateKey.generate())
    for s in (
        seal(other, "GET", "/p/n/v1/info"),
        seal(key.pubkey, "GET", "/p/n/v1/info", kid=kid_of(other)),
    ):
        r = call(c, "GET", "/v1/info", s)
        assert (r.status_code, r.json()) == (400, {"error": "private_envelope_invalid"})
        assert "x-kasgate-encrypted" not in r.headers
    assert not fake.calls


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b'{"v":1}',
        b'{"v":true,"kid":"0000000000000000","epk":"","n":"","ct":""}',
    ],
)
def test_unparseable_envelope_is_plaintext_400(key: p4.SellerKey, body: bytes) -> None:
    c, fake = relay(key)
    r = c.request("GET", "/v1/info", content=body, headers=headers("/p/n/v1/info"))
    assert (r.status_code, r.json()) == (400, {"error": "private_envelope_invalid"})
    assert not fake.calls


def test_all_zero_epk_is_plaintext_400(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    env = {"v": 1, "kid": key.kid, "epk": b64(bytes(32)), "n": b64(bytes(12)), "ct": b64(bytes(32))}
    r = c.request(
        "GET", "/v1/info", content=json.dumps(env).encode(), headers=headers("/p/n/v1/info")
    )
    assert (r.status_code, r.json()) == (400, {"error": "private_envelope_invalid"})
    assert not fake.calls


def _tampered(s: Sealed) -> Sealed:
    env = json.loads(s.envelope)
    ct = bytearray(p4.b64url_decode(env["ct"], label="ct"))
    ct[0] ^= 1
    env["ct"] = b64(bytes(ct))
    s.envelope = json.dumps(env, separators=(",", ":")).encode()
    return s


@pytest.mark.parametrize(
    "make",
    [
        lambda pub: seal(pub, "GET", "/p/n/v1/info", extra_fields={"x": 1}),
        lambda pub: _tampered(seal(pub, "GET", "/p/n/v1/info")),
        lambda pub: seal(pub, "GET", "/p/n/v1/info", plaintext=inner(b"", "a/b", extra=1)),
        lambda pub: seal(
            pub, "GET", "/p/n/v1/info", plaintext=b'{"h":{"upstream-status":"200"},"b":""}'
        ),
        lambda pub: seal(pub, "GET", "/p/n/v1/info", plaintext=b'{"h":{"content-type":1},"b":""}'),
        lambda pub: seal(pub, "GET", "/p/n/v1/info", plaintext=b'{"h":{},"b":"=="}'),
        lambda pub: seal(pub, "GET", "/p/n/v1/info", b"body on a GET"),
    ],
    ids=[
        "unknown_field",
        "aead",
        "extra_inner_key",
        "upstream_status_in_request",
        "h_not_string",
        "bad_b",
        "get_with_body",
    ],
)
def test_openable_bad_envelope_is_encrypted_400(key: p4.SellerKey, make: Any) -> None:
    c, fake = relay(key)
    s = make(key.pubkey)
    r = call(c, "GET", "/v1/info", s)
    assert r.status_code == 400
    assert json.loads(opened(s, r)["body"]) == {"error": "private_envelope_invalid"}
    assert not fake.calls


def test_target_mismatch_fails_aead(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    s = seal(key.pubkey, "GET", "/p/n/v1/info")
    r = c.request("GET", "/v1/info", content=s.envelope, headers=headers("/p/other/v1/info"))
    assert r.status_code == 400 and not fake.calls


def test_no_key_configured_is_plaintext_400() -> None:
    c, fake = relay(None)
    s = seal(raw_pub(X25519PrivateKey.generate()), "GET", "/p/n/v1/info")
    r = call(c, "GET", "/v1/info", s)
    assert (r.status_code, r.json()) == (400, {"error": "private_not_enabled"})
    assert not fake.calls


def test_envelope_size_limit() -> None:
    k = p4.SellerKey(X25519PrivateKey.generate())
    fake = FakeWrpc()
    s = Settings(origin_secret=SECRET, kaspad_wrpc_url="ws://kaspad:18210")
    app = create_app(s, fake, private_key=k)
    big = seal(k.pubkey, "POST", "/p/n/v1/tx/submit", b"x" * (600 * 1024), "application/json")
    c = TestClient(app)
    r = c.post("/v1/tx/submit", content=big.envelope, headers=headers(big.target))
    assert r.status_code == 404  # tx submit is off: the Gate answers before the hook reads the body
    c2, fake2 = relay(k, enable_tx_submit=True)
    r = c2.post("/v1/tx/submit", content=big.envelope, headers=headers(big.target))
    assert (r.status_code, r.json()) == (413, {"error": "body_too_large"})
    assert not fake.calls and not fake2.calls


def test_gate_runs_first_and_stays_plaintext(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    s = seal(key.pubkey, "GET", "/p/n/v1/info")
    h = headers(s.target)
    del h["X-KasGate-Origin-Secret"]
    r = c.request("GET", "/v1/info", content=s.envelope, headers=h)
    assert (r.status_code, r.json()) == (401, {"error": "unauthorized"})
    for method in ("HEAD", "OPTIONS"):
        assert c.request(method, "/v1/info", headers=headers(s.target)).status_code == 404
    assert not fake.calls


@pytest.mark.parametrize("value", ["true", "0", "", "1 "])
def test_non_strict_header_is_plaintext_request(key: p4.SellerKey, value: str) -> None:
    c, fake = relay(key)
    r = c.get("/v1/info", headers={"X-KasGate-Origin-Secret": SECRET, "X-KasGate-Encrypted": value})
    assert r.status_code == 200 and r.json()["version"] == "1.0.0"
    assert "x-kasgate-encrypted" not in r.headers


def test_two_encrypted_headers_is_plaintext_request(key: p4.SellerKey) -> None:
    c, _ = relay(key)
    hdrs = [
        ("X-KasGate-Origin-Secret", SECRET),
        ("X-KasGate-Encrypted", "1"),
        ("X-KasGate-Encrypted", "1"),
    ]
    r = c.request("GET", "/v1/info", headers=hdrs)
    assert r.status_code == 200 and r.json()["isSynced"] is True


def test_plaintext_unchanged_with_key(key: p4.SellerKey) -> None:
    c, fake = relay(key)
    h = {"X-KasGate-Origin-Secret": SECRET}
    assert c.get("/v1/info", headers=h).json()["virtualDaaScore"] == 42
    assert c.get("/v1/fee-estimate?x=1", headers=h).status_code == 422
    assert c.get("/v1/admin", headers=h).status_code == 404
    assert len(fake.calls) == 2


# ------------------------------------------------------------------ hook over an arbitrary handler


def _hook_client(
    key: p4.SellerKey, status: int, body: bytes = b"", **resp_headers: str
) -> TestClient:
    async def handler(request: Request) -> Response:
        if request.url.path == "/raise":
            raise RuntimeError("boom")
        return Response(body, status_code=status, headers=resp_headers or None)

    app = Starlette(
        routes=[Route("/{p:path}", handler, methods=["GET", "POST", "HEAD", "OPTIONS"])]
    )
    return TestClient(Private402Hook(app, key))


def _hook_call(c: TestClient, key: p4.SellerKey, path: str = "/x") -> tuple[Any, Sealed]:
    s = seal(key.pubkey, "GET", "/p/n" + path)
    h = {"X-KasGate-Encrypted": "1", "X-KasGate-Request-Target": s.target}
    r = c.request("GET", path, content=s.envelope, headers=h)
    return r, s


def test_handler_402_is_encrypted_200(key: p4.SellerKey) -> None:
    body = b'{"error":"payment_expired"}'
    c = _hook_client(
        key, 402, body, **{"content-type": "application/json", "www-authenticate": "x"}
    )
    r, s = _hook_call(c, key)
    assert r.status_code == 200
    msg = opened(s, r)
    assert msg == {
        "h": {"content-type": "application/json", "upstream-status": "402"},
        "body": body,
    }
    assert "www-authenticate" not in r.headers


@pytest.mark.parametrize("status", [103, 204, 205, 304])
def test_bodyless_upstream_is_200_with_upstream_status(key: p4.SellerKey, status: int) -> None:
    c = _hook_client(key, status, b"", **{"content-type": "text/plain", "etag": "W/1"})
    r, s = _hook_call(c, key)
    assert r.status_code == 200
    assert opened(s, r) == {"h": {"upstream-status": str(status)}, "body": b""}
    assert "etag" not in r.headers


def test_redirect_is_not_followed_and_location_dropped(key: p4.SellerKey) -> None:
    c = _hook_client(key, 307, b"", location="https://elsewhere.example/")
    r, s = _hook_call(c, key)
    assert r.status_code == 307 and "location" not in r.headers
    assert opened(s, r) == {"h": {}, "body": b""}


def test_handler_raise_is_encrypted_500(key: p4.SellerKey) -> None:
    c = _hook_client(key, 200)
    r, s = _hook_call(c, key, "/raise")
    assert r.status_code == 500
    assert json.loads(opened(s, r)["body"]) == {"error": "internal_error"}


def test_handler_without_response_and_oversize(key: p4.SellerKey) -> None:
    async def silent(scope: Any, receive: Any, send: Any) -> None:
        return None

    c = TestClient(Private402Hook(silent, key))
    r, s = _hook_call(c, key)
    assert r.status_code == 500 and json.loads(opened(s, r)["body"]) == {"error": "internal_error"}

    async def big(request: Request) -> Response:
        return Response(b"x" * 64)

    app = Starlette(routes=[Route("/x", big)])
    c = TestClient(Private402Hook(app, key, max_response_bytes=16))
    r, s = _hook_call(c, key)
    assert r.status_code == 500
    assert json.loads(opened(s, r)["body"]) == {"error": "private_response_too_large"}


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS"])
def test_hook_refuses_head_options(key: p4.SellerKey, method: str) -> None:
    c = _hook_client(key, 200)
    r = c.request(
        method, "/x", headers={"X-KasGate-Encrypted": "1", "X-KasGate-Request-Target": "/x"}
    )
    assert r.status_code == 400
    if method == "OPTIONS":
        assert r.json() == {"error": "private_method_unsupported"}


@pytest.mark.parametrize(
    ("method", "code"),
    [("M-SEARCH", "private_method_unsupported"), ("GE,T", "bad_request"), ("", "bad_request")],
)
def test_hook_method_codes(key: p4.SellerKey, method: str, code: str) -> None:
    import asyncio

    async def never(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("the handler must not run")

    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        sent.append(dict(message))

    scope = {
        "type": "http",
        "method": method,
        "path": "/x",
        "headers": [(b"x-kasgate-encrypted", b"1"), (b"x-kasgate-request-target", b"/x")],
    }
    asyncio.run(Private402Hook(never, key)(scope, receive, send))
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"]) == {"error": code}


def test_inner_request_drops_private_headers(key: p4.SellerKey) -> None:
    seen: dict[str, str] = {}

    async def echo(request: Request) -> Response:
        seen.update(request.headers)
        return Response(await request.body(), media_type="text/plain")

    c = TestClient(Private402Hook(Starlette(routes=[Route("/x", echo, methods=["POST"])]), key))
    s = seal(key.pubkey, "POST", "/p/n/x", b"hello", "text/plain")
    r = c.post(
        "/x",
        content=s.envelope,
        headers={
            "X-KasGate-Encrypted": "1",
            "X-KasGate-Request-Target": s.target,
            "X-KasGate-Private-Index": "5",
            "Content-Type": ENC,
        },
    )
    assert opened(s, r) == {"h": {"content-type": "text/plain; charset=utf-8"}, "body": b"hello"}
    assert seen["content-type"] == "text/plain" and seen["content-length"] == "5"
    assert not {"x-kasgate-encrypted", "x-kasgate-request-target", "x-kasgate-private-index"} & set(
        seen
    )


# ------------------------------------------------------------ SDK vectors (cross-implementation)


def _vectors() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(VECTORS.read_text())
    return data


def test_sdk_vectors_open_and_seal() -> None:
    v = _vectors()
    seller = p4.SellerKey(X25519PrivateKey.from_private_bytes(bytes.fromhex(v["seller"]["sk"])))
    assert seller.pubkey.hex() == v["seller"]["pubkey"] and seller.kid == v["seller"]["kid"]
    for case in v["cases"]:
        req, resp = case["request"], case["response"]
        got = p4.open_request(seller, case["method"], case["target"], req["envelope"].encode())
        assert got.message.body == bytes.fromhex(case["request_body_hex"])
        assert got.message.content_type == case["request_content_type"]
        pt = json.loads(resp["plaintext"])
        status = pt["h"].get("upstream-status")
        msg = p4.InnerMessage(
            p4.b64url_decode(pt["b"], label="b"),
            pt["h"].get("content-type"),
            int(status) if status is not None else None,
        )
        assert msg.to_bytes() == resp["plaintext"].encode()
        sealed = p4.seal_response(
            seller,
            got.reply,
            resp["status"],
            msg,
            ephemeral_key=X25519PrivateKey.from_private_bytes(bytes.fromhex(resp["rsk"])),
            nonce=bytes.fromhex(resp["nonce"]),
        )
        assert sealed == resp["envelope"].encode(), case["name"]


def test_sdk_negative_request_vectors() -> None:
    v = _vectors()
    seller = p4.SellerKey(X25519PrivateKey.from_private_bytes(bytes.fromhex(v["seller"]["sk"])))
    requests = [n for n in v["negative"] if n["kind"] == "request"]
    assert requests
    for neg in requests:
        with pytest.raises(p4.SellerEnvelopeError):
            p4.open_request(seller, neg["method"], neg["target"], neg["envelope"].encode())


def test_buyer_helper_matches_relay() -> None:
    k = p4.SellerKey(X25519PrivateKey.generate())
    s = seal(k.pubkey, "PUT", "/p/n/items?", b"abc", "text/plain")
    got = p4.open_request(k, "put", "/p/n/items?", s.envelope)
    assert (got.message.body, got.message.content_type) == (b"abc", "text/plain")
    env = p4.seal_response(k, got.reply, 201, p4.InnerMessage(b"ok", "text/plain"))
    assert open_response(s, 201, env) == {"h": {"content-type": "text/plain"}, "body": b"ok"}


def test_inner_message_rules() -> None:
    with pytest.raises(p4.EnvelopeInvalid):
        p4.InnerMessage(b"x", None, 204).to_bytes()
    with pytest.raises(p4.EnvelopeInvalid):
        p4.InnerMessage(b"", None, 600).to_bytes()
    assert (
        p4.InnerMessage(b"x", None, 402).to_bytes() == b'{"h":{"upstream-status":"402"},"b":"eA"}'
    )


@pytest.mark.parametrize(
    "content_type", ["text/plain; charset=\u00fc", "\u20ac", "a/b\x00", "a/\x7fb"]
)
def test_non_visible_ascii_content_type_is_encrypted_400(
    key: p4.SellerKey, content_type: str
) -> None:
    # After the request is opened, the reply must be encrypted (19:48), never plaintext 500.
    c, fake = relay(key, enable_tx_submit=True)
    s = seal(key.pubkey, "POST", "/p/n/v1/tx/submit", b"{}", content_type)
    r = call(c, "POST", "/v1/tx/submit", s)
    assert r.status_code == 400
    assert json.loads(opened(s, r)["body"]) == {"error": "private_envelope_invalid"}
    assert not fake.calls


def test_visible_ascii_content_type_accepted(key: p4.SellerKey) -> None:
    c, _ = relay(key)
    s = seal(key.pubkey, "GET", "/p/n/v1/info", b"", "text/plain; charset=utf-8 ~")
    assert call(c, "GET", "/v1/info", s).status_code == 200


def test_settings_errors_do_not_show_origin_secret() -> None:
    secret = secrets.token_urlsafe(32)
    with pytest.raises(ValidationError) as mainnet:
        Settings(
            origin_secret=secret,
            kaspad_wrpc_url="ws://k:1",
            network="mainnet",
            private402_key_file="/srv/keys/k",
        )
    bad = secret[:40] + "!"
    with pytest.raises(ValidationError) as chars:
        Settings(origin_secret=bad, kaspad_wrpc_url="ws://k:1")
    for info in (mainnet, chars):
        # Only the text forms: pydantic's errors()/.json() keep the model input.
        text = str(info.value) + repr(info.value)
        for value in (secret, bad):
            for start in range(len(value) - 7):
                assert value[start : start + 8] not in text


# ------------------------------------------------------------------ logs never carry secrets


@pytest.fixture
def all_logs(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    caplog.set_level(logging.DEBUG)
    yield caplog


def test_logs_have_no_bodies_envelopes_plaintext_or_keys(
    key: p4.SellerKey, all_logs: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    c, fake = relay(key, enable_tx_submit=True, tx_submit_burst=10)
    marker = b"PLAINTEXT-MARKER-7f3a"
    tx = json.dumps({"note": marker.decode()}).encode()
    sent: list[Sealed] = []
    responses: list[bytes] = []
    for s, path in [
        (seal(key.pubkey, "POST", "/p/n/v1/tx/submit", tx, "application/json"), "/v1/tx/submit"),
        (seal(key.pubkey, "GET", "/p/n/v1/info"), "/v1/info"),
        (seal(key.pubkey, "GET", "/p/n/v1/info", extra_fields={"x": 1}), "/v1/info"),
        (_tampered(seal(key.pubkey, "GET", "/p/n/v1/info")), "/v1/info"),
        (seal(raw_pub(X25519PrivateKey.generate()), "GET", "/p/n/v1/info"), "/v1/info"),
    ]:
        sent.append(s)
        responses.append(call(c, "GET" if path == "/v1/info" else "POST", path, s).content)
    fake.error = RuntimeError(marker.decode())
    s = seal(key.pubkey, "GET", "/p/n/v1/info")
    sent.append(s)
    responses.append(call(c, "GET", "/v1/info", s).content)
    # Unparseable-JSON envelope: plaintext 400.
    broken = b'{"v":1,"note":"PLAINTEXT-MARKER-7f3a"'
    r = c.request("GET", "/v1/info", content=broken, headers=headers("/p/n/v1/info"))
    assert (r.status_code, r.json()) == (400, {"error": "private_envelope_invalid"})
    responses.append(r.content)
    # Outer catch: a failure inside the hook after the request was opened (e.g. sealing fails).
    s = seal(key.pubkey, "GET", "/p/n/v1/info")
    sent.append(s)

    def boom(*_a: object, **_k: object) -> bytes:
        raise RuntimeError(marker.decode())

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("app.private_hook.seal_response", boom)
        r = call(c, "GET", "/v1/info", s)
    assert (r.status_code, r.json()) == (500, {"error": "internal_error"})
    assert "x-kasgate-encrypted" not in r.headers
    responses.append(r.content)
    out = capsys.readouterr()
    text = all_logs.text + out.out + out.err
    assert "request handling failed (RuntimeError)" in all_logs.text  # outer catch logged
    assert "private402" in all_logs.text  # the hook does log outcomes
    secret_hex = key.private_key.private_bytes_raw().hex()
    forbidden = [
        marker.decode(),
        broken.decode(),
        secret_hex,
        b64(key.private_key.private_bytes_raw()),
    ]
    for s in sent:
        env = json.loads(s.envelope)
        forbidden += [s.envelope.decode(), env["ct"], env["epk"], s.plaintext.decode()]
        forbidden.append(s.esk.private_bytes_raw().hex())
    for body in responses:
        forbidden.append(body.decode())
        if body.startswith(b'{"v"'):
            forbidden.append(json.loads(body)["ct"])
    for needle in forbidden:
        assert needle not in text
    assert secret_hex not in repr(key) and secret_hex not in str(key)


# ------------------------------------------------------------------ key file and settings


def test_key_file_generate_load_and_permissions(tmp_path: Path) -> None:
    path = tmp_path / "relay.key"
    made = p4.SellerKey.generate_file(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    loaded = p4.SellerKey.from_file(path)
    assert loaded.pubkey == made.pubkey and loaded.kid == kid_of(made.pubkey)
    with pytest.raises(p4.KeyFileError):
        p4.SellerKey.generate_file(path)
    os.chmod(path, 0o640)
    with pytest.raises(p4.KeyFileError, match="chmod 600"):
        p4.SellerKey.from_file(path)
    raw = tmp_path / "raw.key"
    raw.write_bytes(X25519PrivateKey.generate().private_bytes_raw())
    os.chmod(raw, 0o600)
    assert len(p4.SellerKey.from_file(raw).kid) == 16
    short = tmp_path / "short.key"
    short.write_bytes(b"ab" * 16)
    os.chmod(short, 0o600)
    with pytest.raises(p4.KeyFileError):
        p4.SellerKey.from_file(short)
    with pytest.raises(p4.KeyFileError):
        p4.SellerKey.from_file(tmp_path / "missing.key")
    with pytest.raises(TypeError):
        import pickle

        pickle.dumps(loaded)


def test_cli_prints_public_values_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "k"
    assert p4.main(["generate", str(path)]) == 0
    out = capsys.readouterr().out
    key = p4.SellerKey.from_file(path)
    assert out == f"private_pubkey={key.pubkey.hex()}\nkid={key.kid}\n"
    assert key.private_key.private_bytes_raw().hex() not in out
    assert p4.main(["show", str(path)]) == 0 and capsys.readouterr().out == out
    assert p4.main(["generate", str(path)]) == 1
    assert p4.main([]) == 2


def test_settings_key_file(tmp_path: Path) -> None:
    path = tmp_path / "k"
    made = p4.SellerKey.generate_file(path)
    s = Settings(origin_secret=SECRET, kaspad_wrpc_url="ws://k:1", private402_key_file=str(path))
    c = TestClient(create_app(s, FakeWrpc()))
    sealed = seal(made.pubkey, "GET", "/p/n/v1/info")
    assert call(c, "GET", "/v1/info", sealed).status_code == 200
    blank = Settings(origin_secret=SECRET, kaspad_wrpc_url="ws://k:1", private402_key_file=" ")
    assert blank.private402_key_file is None
    with pytest.raises(ValueError, match="testnet-10"):
        Settings(
            origin_secret=SECRET,
            kaspad_wrpc_url="ws://k:1",
            network="mainnet",
            private402_key_file=str(path),
        )
