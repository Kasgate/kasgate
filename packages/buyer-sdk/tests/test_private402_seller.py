"""private402Seller (`Private402Seller`) ASGI middleware and `SellerKey` file handling, per CONTRACTS."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from private402_support import Upstream

from kasgate_client import ConfigurationError, Private402Seller, PrivateEnvelopeInvalid, SellerKey
from kasgate_client.private402 import InnerMessage, open_response, parse_envelope, seal_request

SECRET = b"seller-side plaintext that must never be logged"


@pytest.fixture
def key() -> SellerKey:
    return SellerKey(X25519PrivateKey.generate())


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


def client_for(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://seller.test")


def seal(
    key: SellerKey,
    method: str = "POST",
    target: str = "/p/vault/echo?x=1",
    body: bytes = SECRET,
    content_type: str | None = "text/plain",
):
    return seal_request(key.info, method, target, InnerMessage(body=body, content_type=content_type))


def enc_headers(target: str | None = "/p/vault/echo?x=1", encrypted: str = "1") -> dict[str, str]:
    headers = {"content-type": "application/kasgate-encrypted+json", "x-kasgate-encrypted": encrypted}
    if target is not None:
        headers["x-kasgate-request-target"] = target
    return headers


async def test_decrypts_request_and_encrypts_buffered_response(key: SellerKey, upstream: Upstream, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    app = Private402Seller(upstream, key=key)
    sealed = seal(key)
    async with client_for(app) as http:
        response = await http.post(
            "/p/vault/echo?x=1", content=sealed.envelope, headers={**enc_headers(), "x-kasgate-private-index": "7"}
        )
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/kasgate-encrypted+json"
    assert response.headers.get_list("x-kasgate-encrypted") == ["1"]
    assert "x-seller-secret" not in response.headers  # seller headers other than content-type are dropped
    assert SECRET not in response.content
    message = open_response(sealed, 200, response.content)
    assert message.content_type == "application/json"
    echoed = json.loads(message.body)
    assert echoed["body"] == SECRET.decode() and echoed["content_type"] == "text/plain" and echoed["query"] == "x=1"
    seen = upstream.seen[0]
    assert seen["body"] == SECRET
    assert "x-kasgate-encrypted" not in seen["headers"]
    assert seen["headers"]["content-length"] == str(len(SECRET))
    assert seen["headers"]["x-kasgate-private-index"] == "7"  # the seller records the HD index it was paid on
    assert parse_envelope(response.content).kid == key.kid
    logged = caplog.text
    assert SECRET.decode() not in logged and sealed.envelope.decode() not in logged and response.text not in logged


@pytest.mark.parametrize("value", ["true", "0", "1, 1", "yes"])
async def test_strict_encrypted_header_otherwise_plaintext_passthrough(
    key: SellerKey, upstream: Upstream, value: str
) -> None:
    app = Private402Seller(upstream, key=key)
    async with client_for(app) as http:
        response = await http.post("/p/vault/echo", content=b"plain", headers={"x-kasgate-encrypted": value})
    assert response.status_code == 200 and response.json()["body"] == "plain"
    assert "x-kasgate-encrypted" not in response.headers


async def test_duplicate_encrypted_headers_are_absent(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key)
    async with client_for(app) as http:
        response = await http.post(
            "/p/vault/echo", content=b"plain", headers=[("x-kasgate-encrypted", "1"), ("x-kasgate-encrypted", "1")]
        )
    assert response.json()["body"] == "plain"


async def test_missing_request_target_is_plaintext_400(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key)
    async with client_for(app) as http:
        response = await http.post("/p/vault/echo", content=seal(key).envelope, headers=enc_headers(target=None))
    assert response.status_code == 400 and response.json()["error"] == "private_request_target_missing"
    assert "x-kasgate-encrypted" not in response.headers
    assert upstream.seen == []


async def test_target_mismatch_gets_encrypted_400(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key)
    sealed = seal(key)
    async with client_for(app) as http:
        response = await http.post(
            "/p/vault/echo", content=sealed.envelope, headers=enc_headers(target="/p/vault/other")
        )
    assert response.status_code == 400 and response.headers["x-kasgate-encrypted"] == "1"
    assert upstream.seen == []
    with pytest.raises(PrivateEnvelopeInvalid):  # bound to the target the seller saw, not the buyer's
        open_response(sealed, 400, response.content)


async def test_unknown_field_and_bad_h_get_encrypted_400(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key)
    sealed = seal(key, target="/p/vault/echo")
    obj = json.loads(sealed.envelope)
    obj["note"] = "x"
    async with client_for(app) as http:
        response = await http.post(
            "/p/vault/echo", content=json.dumps(obj).encode(), headers=enc_headers("/p/vault/echo")
        )
    assert response.status_code == 400 and response.headers["x-kasgate-encrypted"] == "1"
    assert upstream.seen == []


async def test_aead_failure_gets_encrypted_400_the_buyer_can_read(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key)
    sealed = seal(key, target="/p/vault/echo")
    env = parse_envelope(sealed.envelope)
    from kasgate_client.private402 import Envelope

    tampered = Envelope(kid=env.kid, epk=env.epk, nonce=env.nonce, ct=bytes([env.ct[0] ^ 1]) + env.ct[1:]).to_bytes()
    from kasgate_client.private402 import SealedRequest

    as_sent = SealedRequest(
        envelope=tampered,
        method=sealed.method,
        target=sealed.target,
        kid=sealed.kid,
        seller_pub=sealed.seller_pub,
        _esk=sealed._esk,
    )
    async with client_for(app) as http:
        response = await http.post("/p/vault/echo", content=tampered, headers=enc_headers("/p/vault/echo"))
    assert response.status_code == 400
    error = open_response(as_sent, 400, response.content)
    assert json.loads(error.body)["error"] == "private_envelope_invalid"
    assert upstream.seen == []


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b'{"v":1}',
        b'{"v":1,"kid":"0000000000000000","epk":"'
        + b"A" * 43
        + b'","n":"AAAAAAAAAAAAAAAA","ct":"AAAAAAAAAAAAAAAAAAAAAA"}',
    ],
)
async def test_unanswerable_envelope_is_plaintext_400(key: SellerKey, upstream: Upstream, body: bytes) -> None:
    app = Private402Seller(upstream, key=key)
    async with client_for(app) as http:
        response = await http.post("/p/vault/echo", content=body, headers=enc_headers("/p/vault/echo"))
    assert response.status_code == 400 and response.json()["error"] == "private_envelope_invalid"
    assert "x-kasgate-encrypted" not in response.headers


@pytest.mark.parametrize("method", ["HEAD", "OPTIONS", "TRACE", "CONNECT"])
async def test_head_options_trace_connect_rejected_in_plaintext(key: SellerKey, upstream: Upstream, method: str) -> None:
    app = Private402Seller(upstream, key=key)
    async with client_for(app) as http:
        response = await http.request(method, "/p/vault/echo", headers=enc_headers("/p/vault/echo"))
    assert response.status_code == 400
    if method != "HEAD":  # a HEAD answer has no body
        assert response.json()["error"] == "private_method_unsupported"
    assert "x-kasgate-encrypted" not in response.headers
    assert upstream.seen == []


@pytest.mark.parametrize("method", ["TRACE", "CONNECT"])
async def test_trace_connect_with_a_valid_envelope_never_reach_the_app(
    key: SellerKey, upstream: Upstream, method: str
) -> None:
    app = Private402Seller(upstream, key=key)
    sealed = seal(key, method="POST", target="/p/vault/echo", body=b"x", content_type=None)
    async with client_for(app) as http:
        response = await http.request(
            method, "/p/vault/echo", content=sealed.envelope, headers=enc_headers("/p/vault/echo")
        )
    assert response.status_code == 400 and response.json()["error"] == "private_method_unsupported"
    assert upstream.seen == []


async def test_upstream_204_becomes_200_with_upstream_status(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key)
    sealed = seal(key, method="DELETE", target="/p/vault/empty", body=b"", content_type=None)
    async with client_for(app) as http:
        response = await http.request(
            "DELETE", "/p/vault/empty", content=sealed.envelope, headers=enc_headers("/p/vault/empty")
        )
    assert response.status_code == 200
    message = open_response(sealed, 200, response.content)
    assert message.body == b"" and message.upstream_status == 204 and message.content_type is None


def status_app(status: int, body: bytes = b"", headers: list[tuple[bytes, bytes]] | None = None) -> Any:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": status, "headers": headers or []})
        await send({"type": "http.response.body", "body": body})

    return app


@pytest.mark.parametrize("status", [205, 100, 101, 199])
async def test_no_body_statuses_map_to_200_with_upstream_status(key: SellerKey, status: int) -> None:
    sealed = seal(key, method="POST", target="/p/vault/x")
    async with client_for(Private402Seller(status_app(status, b"ignored"), key=key)) as http:
        response = await http.post("/p/vault/x", content=sealed.envelope, headers=enc_headers("/p/vault/x"))
    assert response.status_code == 200
    message = open_response(sealed, 200, response.content)
    assert message.body == b"" and message.upstream_status == status


@pytest.mark.parametrize("status", [99, 600, 0, 1000, -1])
async def test_invalid_app_status_is_encrypted_500(key: SellerKey, status: int, caplog) -> None:
    sealed = seal(key, target="/p/vault/x")
    async with client_for(Private402Seller(status_app(status, b"x"), key=key)) as http:
        response = await http.post("/p/vault/x", content=sealed.envelope, headers=enc_headers("/p/vault/x"))
    assert response.status_code == 500 and response.headers["x-kasgate-encrypted"] == "1"
    assert json.loads(open_response(sealed, 500, response.content).body)["error"] == "internal_error"


async def test_non_integer_app_status_is_encrypted_500(key: SellerKey) -> None:
    sealed = seal(key, target="/p/vault/x")
    async with client_for(Private402Seller(status_app("200 OK"), key=key)) as http:  # type: ignore[arg-type]
        response = await http.post("/p/vault/x", content=sealed.envelope, headers=enc_headers("/p/vault/x"))
    assert response.status_code == 500
    assert json.loads(open_response(sealed, 500, response.content).body)["error"] == "internal_error"


async def test_handler_402_is_an_encrypted_200_with_upstream_status(key: SellerKey) -> None:
    terms = b'{"error":"payment_expired","message":"handler says so"}'
    app = status_app(
        402,
        terms,
        [
            (b"content-type", b"application/json"),
            (b"payment-required", b"abc"),
            (b"x-internal", b"secret-header"),
            (b"x-kasgate-encrypted", b"1"),
        ],
    )
    sealed = seal(key, target="/p/vault/x")
    async with client_for(Private402Seller(app, key=key)) as http:
        response = await http.post("/p/vault/x", content=sealed.envelope, headers=enc_headers("/p/vault/x"))
    assert response.status_code == 200 and response.headers["x-kasgate-encrypted"] == "1"
    assert response.headers["content-type"] == "application/kasgate-encrypted+json"
    assert terms not in response.content and b"payment_expired" not in response.content
    for name in ("payment-required", "x-internal"):
        assert name not in response.headers  # no handler header reaches the wire, encrypted or not
    message = open_response(sealed, 200, response.content)
    assert message.body == terms and message.content_type == "application/json" and message.upstream_status == 402
    assert json.loads(message.to_bytes(response=True))["h"] == {
        "content-type": "application/json",
        "upstream-status": "402",
    }


async def test_kid_mismatch_is_plaintext_400(key: SellerKey, upstream: Upstream) -> None:
    other = SellerKey(X25519PrivateKey.generate())
    sealed = seal(other, target="/p/vault/echo")
    async with client_for(Private402Seller(upstream, key=key)) as http:
        response = await http.post("/p/vault/echo", content=sealed.envelope, headers=enc_headers("/p/vault/echo"))
    assert response.status_code == 400 and response.json()["error"] == "private_envelope_invalid"
    assert "x-kasgate-encrypted" not in response.headers and upstream.seen == []


@pytest.mark.parametrize("method", ["BAD METHOD", "PO/ST", "GE T", "GET\t", "", "G\u00cbT"])
async def test_non_token_method_is_plaintext_400_bad_request(key: SellerKey, upstream: Upstream, method: str) -> None:
    app = Private402Seller(upstream, key=key)
    scope = {
        "type": "http",
        "method": method,
        "path": "/p/vault/x",
        "raw_path": b"/p/vault/x",
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in enc_headers("/p/vault/x").items()],
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": seal(key, target="/p/vault/x").envelope, "more_body": False}

    async def send(message: Any) -> None:
        sent.append(dict(message))

    await app(scope, receive, send)
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"])["error"] == "bad_request"
    assert upstream.seen == []


@pytest.mark.parametrize("method", ["M-SEARCH", "GET1", "m-search"])
async def test_token_method_envelope_cannot_carry_is_plaintext_400(key: SellerKey, upstream: Upstream, method: str) -> None:
    app = Private402Seller(upstream, key=key)
    scope = {
        "type": "http",
        "method": method,
        "path": "/p/vault/x",
        "raw_path": b"/p/vault/x",
        "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in enc_headers("/p/vault/x").items()],
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": seal(key, target="/p/vault/x").envelope, "more_body": False}

    async def send(message: Any) -> None:
        sent.append(dict(message))

    await app(scope, receive, send)
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"])["error"] == "private_method_unsupported"
    assert upstream.seen == []


@pytest.mark.parametrize("target", ["/p/vault/x\r\nX-Evil: 1", "/p/vault/x\ny", "p/vault/x", "", "/p/\u00e9"])
async def test_bad_request_target_is_plaintext_400(key: SellerKey, upstream: Upstream, target: str) -> None:
    app = Private402Seller(upstream, key=key)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/p/vault/x",
        "raw_path": b"/p/vault/x",
        "query_string": b"",
        "headers": [
            (b"x-kasgate-encrypted", b"1"),
            (b"x-kasgate-request-target", target.encode("utf-8")),
        ],
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": seal(key, target="/p/vault/x").envelope, "more_body": False}

    async def send(message: Any) -> None:
        sent.append(dict(message))

    await app(scope, receive, send)
    assert sent[0]["status"] == 400
    assert json.loads(sent[1]["body"])["error"] == "private_request_target_missing"
    assert all(dict(m.get("headers") or []).get(b"x-kasgate-encrypted") is None for m in sent)
    assert upstream.seen == []


async def test_failure_before_any_response_is_a_plaintext_500_not_an_exception(key: SellerKey, caplog) -> None:
    import kasgate_client.private_seller as module

    app = Private402Seller(status_app(200, b"x"), key=key)
    sealed = seal(key, target="/p/vault/x")

    def broken(*args: Any, **kwargs: Any) -> bytes:
        raise RuntimeError("sealing failed")

    original = module.seal_response
    module.seal_response = broken  # type: ignore[assignment]
    try:
        async with client_for(app) as http:
            response = await http.post("/p/vault/x", content=sealed.envelope, headers=enc_headers("/p/vault/x"))
    finally:
        module.seal_response = original
    assert response.status_code == 500 and response.json()["error"] == "internal_error"
    assert "x-kasgate-encrypted" not in response.headers
    assert "RuntimeError" in caplog.text and sealed.envelope.decode() not in caplog.text


async def test_plaintext_requests_keep_app_exceptions(key: SellerKey) -> None:
    async def boom(scope: Any, receive: Any, send: Any) -> None:
        raise RuntimeError("plain request, not ours to swallow")

    with pytest.raises(RuntimeError):
        await Private402Seller(boom, key=key)({"type": "http", "method": "GET", "headers": []}, None, None)  # type: ignore[arg-type]


async def test_304_also_maps_to_200() -> None:
    key = SellerKey(X25519PrivateKey.generate())

    async def not_modified(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 304, "headers": [(b"etag", b'"x"')]})
        await send({"type": "http.response.body", "body": b""})

    sealed = seal(key, method="GET", target="/p/vault/x", body=b"", content_type=None)
    async with client_for(Private402Seller(not_modified, key=key)) as http:
        response = await http.request("GET", "/p/vault/x", content=sealed.envelope, headers=enc_headers("/p/vault/x"))
    assert response.status_code == 200
    assert open_response(sealed, 200, response.content).upstream_status == 304
    assert "etag" not in response.headers


async def test_app_exception_is_encrypted_500_without_body_in_logs(key: SellerKey, upstream: Upstream, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    app = Private402Seller(upstream, key=key)
    sealed = seal(key, target="/p/vault/boom")
    async with client_for(app) as http:
        response = await http.post("/p/vault/boom", content=sealed.envelope, headers=enc_headers("/p/vault/boom"))
    assert response.status_code == 500
    assert json.loads(open_response(sealed, 500, response.content).body)["error"] == "internal_error"
    assert SECRET.decode() not in caplog.text and "RuntimeError" in caplog.text


async def test_streamed_response_is_buffered_and_size_capped(key: SellerKey) -> None:
    async def streaming(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        for part in (b"ab", b"cd", b"ef"):
            await send({"type": "http.response.body", "body": part, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    sealed = seal(key, target="/p/vault/s")
    async with client_for(Private402Seller(streaming, key=key)) as http:
        response = await http.post("/p/vault/s", content=sealed.envelope, headers=enc_headers("/p/vault/s"))
    assert open_response(sealed, 200, response.content).body == b"abcdef"

    sealed = seal(key, target="/p/vault/s")
    async with client_for(Private402Seller(streaming, key=key, max_response_bytes=4)) as http:
        response = await http.post("/p/vault/s", content=sealed.envelope, headers=enc_headers("/p/vault/s"))
    assert response.status_code == 500
    assert json.loads(open_response(sealed, 500, response.content).body)["error"] == "private_response_too_large"


async def test_request_size_cap(key: SellerKey, upstream: Upstream) -> None:
    app = Private402Seller(upstream, key=key, max_body_bytes=10)
    async with client_for(app) as http:
        response = await http.post("/p/vault/echo", content=seal(key).envelope, headers=enc_headers())
    assert response.status_code == 413 and upstream.seen == []


async def test_non_http_scopes_pass_through(key: SellerKey) -> None:
    seen: list[str] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        seen.append(scope["type"])

    await Private402Seller(app, key=key)({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    assert seen == ["lifespan"]


# ------------------------------------------------------------------ key files


def test_key_file_hex_raw_pem_and_permissions(tmp_path: Path) -> None:
    secret = X25519PrivateKey.generate()
    expected = SellerKey(secret)
    hex_file = tmp_path / "hex.key"
    hex_file.write_text(secret.private_bytes_raw().hex() + "\n")
    raw_file = tmp_path / "raw.key"
    raw_file.write_bytes(secret.private_bytes_raw())
    pem_file = tmp_path / "pem.key"
    pem_file.write_bytes(secret.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    for file in (hex_file, raw_file, pem_file):
        os.chmod(file, 0o600)
        assert SellerKey.from_file(file).pubkey == expected.pubkey
    os.chmod(hex_file, 0o644)
    with pytest.raises(ConfigurationError, match="chmod 600"):
        SellerKey.from_file(hex_file)
    assert SellerKey.from_file(hex_file, allow_group_readable=True).kid == expected.kid
    app = Private402Seller(Upstream(), key_path=pem_file)
    assert app.info.pubkey == expected.pubkey


@pytest.mark.parametrize(
    "content", [b"", b"zz" * 32, b"00" * 31, b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n"]
)
def test_bad_key_files_never_echo_content(tmp_path: Path, content: bytes) -> None:
    file = tmp_path / "bad.key"
    file.write_bytes(content)
    os.chmod(file, 0o600)
    with pytest.raises(ConfigurationError) as info:
        SellerKey.from_file(file)
    if content:
        assert content.decode(errors="ignore").strip() not in str(info.value)


def test_32_ascii_hex_digit_file_is_a_truncated_hex_key(tmp_path: Path) -> None:
    file = tmp_path / "short.key"
    file.write_bytes(os.urandom(16).hex().encode("ascii"))
    os.chmod(file, 0o600)
    with pytest.raises(ConfigurationError, match="truncated hex key") as info:
        SellerKey.from_file(file)
    assert file.read_text().strip() not in str(info.value)
    raw = tmp_path / "raw.key"
    raw.write_bytes(bytes(range(0x80, 0xA0)))  # 32 genuine raw bytes still load
    os.chmod(raw, 0o600)
    assert SellerKey.from_file(raw).kid


def test_ed25519_pem_is_rejected(tmp_path: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    file = tmp_path / "ed.key"
    file.write_bytes(Ed25519PrivateKey.generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    os.chmod(file, 0o600)
    with pytest.raises(ConfigurationError, match="X25519"):
        SellerKey.from_file(file)


def test_generate_file_is_0600_and_never_overwrites(tmp_path: Path) -> None:
    file = tmp_path / "new.key"
    key = SellerKey.generate_file(file)
    assert (file.stat().st_mode & 0o777) == 0o600
    assert SellerKey.from_file(file).pubkey == key.pubkey
    with pytest.raises(ConfigurationError):
        SellerKey.generate_file(file)
    assert repr(key) == f"SellerKey(kid={key.kid!r})" and file.read_text().strip() not in repr(key)
    with pytest.raises(TypeError):
        __import__("pickle").dumps(key)


def test_exactly_one_key_source(key: SellerKey, tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        Private402Seller(Upstream())
    with pytest.raises(ConfigurationError):
        Private402Seller(Upstream(), key=key, key_path=tmp_path / "x")
    with pytest.raises(ConfigurationError):
        Private402Seller(Upstream(), key_path=tmp_path / "missing")
