"""kasgate-private-402-v1 (Phase 4A PR 2): gateway checks, blind routing, metadata publication, logging and IP rules.

Fixture keys only: PUBKEY is the public X25519 key of RFC 7748 section 6.1 and XPUB is the contract's public test
vector (throwaway mnemonic). Envelopes are shape-valid filler bytes; the gateway never decrypts.
"""

import base64
import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import channel_gateway
from app.config import get_settings
from app.models import Endpoint
from app.private402 import (
    EnvelopeShapeError,
    PrivateConfigError,
    check_envelope_shape,
    encrypted_flag,
    private_kid,
    request_target,
    validate_hd_xpub,
)
from app.schemas import HEADER_PAYMENT_REQUIRED, HEADER_PREPAID_DEBIT, PaymentRequired, prepaid_body_hash
from app.security import (
    PRIVATE_RATE_LIMIT_STATE,
    RATE_LIMIT_KEY_PREFIX,
    PrivateRequestPrivacyMiddleware,
    encrypt_headers,
    private_rate_limit_subject,
)
from app.x25519 import is_low_order_x25519
from tests.conftest import PAYER_ADDRESS, Seed, Upstream, bearer, make_asgi_client, seed_endpoint
from tests.test_prepaid import add_endpoint, debit_header, fund, get_debit_challenge

PUBKEY = "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a"
KID = hashlib.sha256(bytes.fromhex(PUBKEY)).hexdigest()[:16]
XPUB = "kpub2J6TELreGqzHDnLhBTPoeLtXk8JU4kqGDuTewqGpgh9Dbju83DWuhbuSd8Tha5DeGTt3QHy2BouW5Vrj1A25qieWCikmGanFrcfM5RzFP54"
METADATA = {"v": 1, "pubkey": PUBKEY, "kid": KID}
ENCRYPTED = "X-KasGate-Encrypted"
TARGET = "X-KasGate-Request-Target"
INDEX = "X-KasGate-Private-Index"
CALLER_IP = "203.0.113.9"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def envelope(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "v": 1,
        "kid": KID,
        "epk": b64url(b"\x09" * 32),
        "n": b64url(b"\x07" * 12),
        "ct": b64url(b"\x05" * 40),
    }
    document.update(overrides)
    return document


def envelope_bytes(**overrides: Any) -> bytes:
    return json.dumps(envelope(**overrides), separators=(",", ":"), sort_keys=True).encode("utf-8")


def b58check(payload: bytes) -> str:
    raw = payload + hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4]
    number = int.from_bytes(raw, "big")
    out = ""
    while number:
        number, rem = divmod(number, 58)
        out = _B58[rem] + out
    return "1" * (len(raw) - len(raw.lstrip(b"\x00"))) + out


def xpub_payload() -> bytes:
    number = 0
    for char in XPUB:
        number = number * 58 + _B58.index(char)
    return number.to_bytes(82, "big")[:78]


def xpub_variant(
    *, version: str | None = None, depth: int | None = None, child: int | None = None, key: bytes | None = None
) -> str:
    payload = bytearray(xpub_payload())
    if version is not None:
        payload[0:4] = bytes.fromhex(version)
    if depth is not None:
        payload[4] = depth
    if child is not None:
        payload[9:13] = child.to_bytes(4, "big")
    if key is not None:
        payload[45:78] = key
    return b58check(bytes(payload))


OTHER_XPUB = xpub_variant(key=bytes.fromhex("0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"))


async def make_private(
    maker: async_sessionmaker[AsyncSession], slug: str, *, enabled: bool = True, **values: Any
) -> None:
    async with maker() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.slug == slug)
            .values(**{"private_402_enabled": enabled, "private_pubkey": PUBKEY, "private_hd_xpub": XPUB, **values})
        )
        await session.commit()


@pytest.fixture
async def shop(sessionmaker: async_sessionmaker[AsyncSession]) -> Seed:
    """ "weather" (20 KAS, on-chain, not private), "cheap" (prepaid_only, private) and "plain" (prepaid_only)."""
    seed = await seed_endpoint(sessionmaker)
    await add_endpoint(sessionmaker, seed.merchant_id, "cheap")
    await add_endpoint(sessionmaker, seed.merchant_id, "plain")
    # "cheap" holds a different account key: one xpub belongs to one endpoint (PR 3 review item 5).
    await make_private(sessionmaker, "cheap", private_hd_xpub=OTHER_XPUB)
    return seed


# ---------------------------------------------------------------- unit: kid, flag, target, envelope shape


def test_kid_hashes_the_raw_pubkey_bytes_not_the_hex_string() -> None:
    assert private_kid(PUBKEY) == KID
    assert private_kid(PUBKEY) != hashlib.sha256(PUBKEY.encode()).hexdigest()[:16]
    assert len(KID) == 16 and KID.lower() == KID


@pytest.mark.parametrize(
    ("values", "expected"),
    [(["1"], True), ([], False), (["0"], False), (["true"], False), (["01"], False), (["1", "1"], False)],
)
def test_encrypted_flag_is_exactly_one_copy_of_1(values: list[str], expected: bool) -> None:
    assert encrypted_flag(values) is expected


@pytest.mark.parametrize(
    ("raw_path", "query", "expected"),
    [
        (b"/p/x", b"", "/p/x"),
        (b"/p/x?", b"", "/p/x"),
        (b"/p/x/a%20b", b"q=1&r=%2F", "/p/x/a%20b?q=1&r=%2F"),
    ],
)
def test_request_target_matches_the_receipt_normalization(raw_path: bytes, query: bytes, expected: str) -> None:
    assert request_target({"raw_path": raw_path, "query_string": query, "path": "/ignored"}) == expected


def test_shape_check_accepts_a_well_formed_envelope_and_ignores_unknown_fields() -> None:
    check_envelope_shape(envelope_bytes(), KID)
    check_envelope_shape(envelope_bytes(extra="kept", ct=b64url(b"\x00" * 16)), KID)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"\xff\xfe{}",
        b"[1]",
        envelope_bytes(v=2),
        envelope_bytes(v=True),
        envelope_bytes(v="1"),
        envelope_bytes(v=1.0),
        envelope_bytes(kid="0" * 16),
        envelope_bytes(kid=KID.upper()),
        envelope_bytes(epk=b64url(b"\x09" * 31)),
        envelope_bytes(epk=b64url(b"\x09" * 33)),
        envelope_bytes(n=b64url(b"\x07" * 11)),
        envelope_bytes(ct=b64url(b"\x05" * 15)),
        envelope_bytes(epk=b64url(b"\x09" * 32) + "="),
        envelope_bytes(epk=base64.b64encode(b"\xfb" * 32).decode()),
        envelope_bytes(n="AAAAAAAAAAAAAAAB"[:-1] + "*"),
        envelope_bytes(ct=12345),
        b'{"v":1,"v":1,"kid":"' + KID.encode() + b'","epk":"x","n":"x","ct":"x"}',
    ],
)
def test_shape_check_rejects(body: bytes) -> None:
    with pytest.raises(EnvelopeShapeError):
        check_envelope_shape(body, KID)


def test_shape_check_rejects_non_canonical_base64url() -> None:
    canonical = b64url(b"\x05" * 17)
    assert canonical.endswith("U")
    malleable = canonical[:-1] + "V"  # same 17 bytes, one padding bit set
    assert base64.urlsafe_b64decode(malleable + "=") == b"\x05" * 17
    with pytest.raises(EnvelopeShapeError):
        check_envelope_shape(envelope_bytes(ct=malleable), KID)


# ---------------------------------------------------------------- unit: xpub validation


def test_xpub_accepts_the_contract_vector_and_its_ktub_form() -> None:
    validate_hd_xpub(XPUB)
    ktub = xpub_variant(version="0390a241")
    assert ktub.startswith("ktub")
    validate_hd_xpub(ktub)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "kpub" + "1" * 300,
        XPUB[:-1] + ("1" if XPUB[-1] != "1" else "2"),
        "kpub0OIl",
        "kpubé",
        xpub_variant(version="0488b21e"),
        xpub_variant(version="038f2ef4", key=b"\x00" + b"\x01" * 32),
        xpub_variant(version="03909e07", key=b"\x00" + b"\x01" * 32),
        xpub_variant(key=b"\x00" + b"\x01" * 32),
        xpub_variant(depth=2),
        xpub_variant(depth=4),
        xpub_variant(child=0),
        xpub_variant(child=0x80000001),
        xpub_variant(key=b"\x02" + b"\xff" * 32),
        b58check(xpub_payload()[:77]),
    ],
)
def test_xpub_rejections_are_all_private_hd_xpub_invalid(value: str) -> None:
    with pytest.raises(PrivateConfigError) as caught:
        validate_hd_xpub(value)
    assert caught.value.error == "private_hd_xpub_invalid"
    assert caught.value.status_code == 422


def test_private_key_versions_encode_as_kprv_and_ktrv() -> None:
    assert xpub_variant(version="038f2ef4", key=b"\x00" + b"\x01" * 32).startswith("kprv")
    assert xpub_variant(version="03909e07", key=b"\x00" + b"\x01" * 32).startswith("ktrv")


# ---------------------------------------------------------------- unit: hashed rate-limit subject and middleware


def test_private_rate_limit_subject_is_an_hmac_that_rotates_daily() -> None:
    today = datetime(2026, 12, 10, 12, tzinfo=UTC)
    first = private_rate_limit_subject(CALLER_IP, now=today)
    assert first.startswith("iph:") and len(first) == 4 + 64
    assert CALLER_IP not in first
    assert private_rate_limit_subject(CALLER_IP, now=today + timedelta(hours=1)) == first
    assert private_rate_limit_subject("203.0.113.10", now=today) != first
    tomorrow = private_rate_limit_subject(CALLER_IP, now=today + timedelta(days=1))
    assert tomorrow != first


async def test_middleware_hashes_and_clears_the_client_of_encrypted_requests_only() -> None:
    seen: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        seen.append(dict(scope))

    middleware = PrivateRequestPrivacyMiddleware(inner)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(_message: Any) -> None:
        return None

    encrypted_scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/p/cheap",
        "headers": [(b"x-kasgate-encrypted", b"1")],
        "client": (CALLER_IP, 4242),
    }
    await middleware(encrypted_scope, receive, send)
    # The server keeps its own reference to this dict for the access log: it must not hold the IP any more.
    assert encrypted_scope["client"] is None
    subject = encrypted_scope["state"][PRIVATE_RATE_LIMIT_STATE]
    assert subject.startswith("iph:") and CALLER_IP not in json.dumps(seen[0], default=str)

    plain_scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/p/cheap",
        "headers": [(b"x-kasgate-encrypted", b"yes")],
        "client": (CALLER_IP, 4242),
    }
    await middleware(plain_scope, receive, send)
    assert plain_scope["client"] == (CALLER_IP, 4242)
    assert PRIVATE_RATE_LIMIT_STATE not in plain_scope.get("state", {})


# ---------------------------------------------------------------- merchant API: enable rules


def endpoint_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": "Private",
        "upstream_url": "https://api.upstream.test/private",
        "price_sompi": 1_000,
        "prepaid_only": True,
        "private_402_enabled": True,
        "private_pubkey": PUBKEY,
        "private_hd_xpub": XPUB,
    }
    body.update(overrides)
    return body


async def test_create_private_endpoint_and_read_it_back(client: httpx.AsyncClient, shop: Seed) -> None:
    response = await client.post("/v1/endpoints", json=endpoint_body(), headers=bearer(shop.api_key))
    assert response.status_code == 201, response.text
    read = response.json()
    assert read["private_402_enabled"] is True
    assert read["private_pubkey"] == PUBKEY
    assert read["private_hd_xpub"] == XPUB
    assert "private_hd_next_index" not in read


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"price_sompi": None, "price_currency": "USD", "price_usd_micros": 10_000}, "private_unsupported"),
        (
            {
                "price_sompi": None,
                "pricing_mode": "metered",
                "unit": "request_kb",
                "price_per_unit_kas": "0.00001",
                "max_units_per_call": 10,
            },
            "private_unsupported",
        ),
        ({"private_hd_xpub": None}, "private_keys_required"),
        ({"private_pubkey": None}, "private_keys_required"),
        ({"private_hd_xpub": XPUB[:-1] + "x"}, "private_hd_xpub_invalid"),
        ({"private_402_enabled": False, "private_hd_xpub": "kpubnotakey"}, "private_hd_xpub_invalid"),
    ],
)
async def test_create_rejects(client: httpx.AsyncClient, shop: Seed, overrides: dict[str, Any], code: str) -> None:
    response = await client.post("/v1/endpoints", json=endpoint_body(**overrides), headers=bearer(shop.api_key))
    assert response.status_code == 422, response.text
    assert response.json()["error"] == code
    assert isinstance(response.json()["detail"], str)


async def test_create_rejects_a_malformed_pubkey(client: httpx.AsyncClient, shop: Seed) -> None:
    response = await client.post(
        "/v1/endpoints", json=endpoint_body(private_pubkey=PUBKEY.upper()), headers=bearer(shop.api_key)
    )
    assert response.status_code == 422


async def test_enable_is_testnet_only(client: httpx.AsyncClient, shop: Seed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "kaspa_network", "kaspa:mainnet")
    response = await client.post("/v1/endpoints", json=endpoint_body(), headers=bearer(shop.api_key))
    assert response.status_code == 422
    assert response.json()["error"] == "private_testnet_only"


async def endpoint_id(maker: async_sessionmaker[AsyncSession], slug: str) -> uuid.UUID:
    async with maker() as session:
        return (await session.execute(select(Endpoint.id).where(Endpoint.slug == slug))).scalar_one()


async def stored(maker: async_sessionmaker[AsyncSession], slug: str) -> Endpoint:
    async with maker() as session:
        return (await session.execute(select(Endpoint).where(Endpoint.slug == slug))).scalar_one()


async def test_update_enable_and_merged_row_rules(
    client: httpx.AsyncClient, shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    plain = await endpoint_id(sessionmaker, "plain")
    url = f"/v1/endpoints/{plain}"
    auth = bearer(shop.api_key)
    response = await client.patch(url, json={"private_402_enabled": True}, headers=auth)
    assert response.status_code == 422 and response.json()["error"] == "private_keys_required"
    response = await client.patch(
        url, json={"private_402_enabled": True, "private_pubkey": PUBKEY, "private_hd_xpub": XPUB}, headers=auth
    )
    assert response.status_code == 200, response.text
    assert response.json()["private_402_enabled"] is True
    for change, code in (
        ({"private_pubkey": None}, "private_keys_required"),
        ({"private_hd_xpub": None}, "private_keys_required"),
        ({"private_hd_xpub": xpub_variant(depth=2)}, "private_hd_xpub_invalid"),
    ):
        response = await client.patch(url, json=change, headers=auth)
        assert response.status_code == 422, (change, response.text)
        assert response.json()["error"] == code
    row = await stored(sessionmaker, "plain")
    assert row.prepaid_only is True and row.private_pubkey == PUBKEY and row.private_hd_xpub == XPUB
    # PR 3: a private endpoint may take on-chain payments (to HD-derived addresses).
    response = await client.patch(url, json={"prepaid_only": False, "price_sompi": 100_000_000}, headers=auth)
    assert response.status_code == 200, response.text
    assert response.json()["prepaid_only"] is False and response.json()["private_402_enabled"] is True
    response = await client.patch(url, json={"private_402_enabled": None}, headers=auth)
    assert response.status_code == 422
    response = await client.patch(url, json={"private_402_enabled": False, "private_pubkey": None}, headers=auth)
    assert response.status_code == 200
    assert response.json()["private_402_enabled"] is False and response.json()["private_pubkey"] is None


# ---------------------------------------------------------------- metadata publication


async def test_directory_and_catalog_publish_private402_only_when_enabled(
    client: httpx.AsyncClient, shop: Seed
) -> None:
    directory = (await client.get("/v1/directory")).json()["endpoints"]
    catalog = (await client.get("/v1/catalog")).json()["items"]
    well_known = (await client.get("/.well-known/x402")).json()["items"]
    for listing in (directory, catalog, well_known):
        by_slug = {entry["slug"]: entry for entry in listing}
        assert by_slug["cheap"]["private402"] == METADATA
        assert "private402" not in by_slug["plain"]
        assert "private402" not in by_slug["weather"]
    item = (await client.get("/v1/catalog/cheap")).json()
    assert item.get("private402", METADATA) == METADATA


async def test_prepaid_only_private_402_mirrors_private402_in_the_body_only(
    client: httpx.AsyncClient, shop: Seed
) -> None:
    response = await client.get("/p/cheap")
    assert response.status_code == 402
    assert HEADER_PAYMENT_REQUIRED not in response.headers
    body = response.json()
    assert body["error"] == "payment_required"
    assert body["extensions"] == {"kasgate": {"private402": METADATA}}
    assert len(body["accepts"]) == 1


async def test_non_private_402_handshake_is_unchanged(client: httpx.AsyncClient, shop: Seed) -> None:
    response = await client.get("/p/weather")
    assert response.status_code == 402
    assert HEADER_PAYMENT_REQUIRED in response.headers
    assert set(response.json()["extensions"]) == {"bazaar"}
    decoded = json.loads(base64.b64decode(response.headers[HEADER_PAYMENT_REQUIRED]))
    assert "private402" not in json.dumps(decoded)
    plain = await client.get("/p/plain")
    assert plain.status_code == 402 and "extensions" not in plain.json()


# ---------------------------------------------------------------- gateway checks and their order


async def test_encrypted_request_on_a_disabled_endpoint_is_private_not_enabled_first(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream
) -> None:
    for method, body in (("POST", b"not an envelope"), ("GET", b""), ("HEAD", b""), ("OPTIONS", b"")):
        response = await client.request(method, "/p/plain", content=body or None, headers={ENCRYPTED: "1"})
        assert response.status_code == 400, method
        if method != "HEAD":
            assert response.json()["error"] == "private_not_enabled"
        assert HEADER_PAYMENT_REQUIRED not in response.headers
    response = await client.get("/p/weather", headers={ENCRYPTED: "1"})
    assert response.status_code == 400 and response.json()["error"] == "private_not_enabled"
    assert HEADER_PAYMENT_REQUIRED not in response.headers
    assert upstream.requests == []


async def test_other_encrypted_header_values_are_treated_as_absent(client: httpx.AsyncClient, shop: Seed) -> None:
    for value in ("0", "true", "yes", "01"):
        response = await client.get("/p/weather", headers={ENCRYPTED: value})
        assert response.status_code == 402, value
        assert HEADER_PAYMENT_REQUIRED in response.headers


async def test_head_and_options_are_private_method_unsupported_before_the_shape_check(
    client: httpx.AsyncClient, shop: Seed
) -> None:
    head = await client.request("HEAD", "/p/cheap", headers={ENCRYPTED: "1"})
    assert head.status_code == 400
    options = await client.request("OPTIONS", "/p/cheap", headers={ENCRYPTED: "1"})
    assert options.status_code == 400 and options.json()["error"] == "private_method_unsupported"


@pytest.mark.parametrize(
    "body", [b"", b"{}", envelope_bytes(v=2), envelope_bytes(kid="f" * 16), envelope_bytes(epk="AAAA")]
)
async def test_bad_envelopes_are_400_before_any_402_or_payment(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream, body: bytes
) -> None:
    response = await client.post("/p/cheap", content=body, headers={ENCRYPTED: "1", HEADER_PREPAID_DEBIT: "garbage"})
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "private_envelope_invalid"
    assert "extensions" not in response.json()
    assert upstream.requests == []


async def test_a_valid_envelope_without_payment_gets_the_normal_402(client: httpx.AsyncClient, shop: Seed) -> None:
    response = await client.post("/p/cheap", content=envelope_bytes(), headers={ENCRYPTED: "1"})
    assert response.status_code == 402
    assert response.json()["extensions"]["kasgate"]["private402"] == METADATA


async def test_unknown_method_on_a_private_endpoint_keeps_405_for_plain_requests(
    client: httpx.AsyncClient, shop: Seed
) -> None:
    response = await client.put("/p/cheap", content=b"x")
    assert response.status_code == 405


# ---------------------------------------------------------------- PR 3: on-chain private endpoints


async def test_private_endpoint_that_is_not_prepaid_only_pays_a_derived_address(
    client: httpx.AsyncClient, shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    await make_private(sessionmaker, "weather")
    derived = [
        "kaspatest:qrrg3turpmj0a07puu2aetykrlrrucayl6a688v48fc08frjxce0qzyrpq8xr",
        "kaspatest:qzrx3r2u9dyku4wssn6h8fhcv30y8s643eqswls5tx9ecqrv8tklx6tcvk70j",
    ]
    for response, address in zip(
        (
            await client.get("/p/weather"),
            await client.post("/p/weather", content=envelope_bytes(), headers={ENCRYPTED: "1"}),
        ),
        derived,
        strict=True,
    ):
        assert response.status_code == 402, response.text
        assert PaymentRequired.from_header(response.headers[HEADER_PAYMENT_REQUIRED]).payTo == address
        assert response.json()["extensions"]["kasgate"]["private402"] == METADATA
    assert upstream.requests == []


async def test_only_prepaid_only_private_endpoints_take_no_channels(
    shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(channel_gateway, "channels_enabled", lambda: True)
    row = await stored(sessionmaker, "cheap")
    row.channels_enabled = True
    assert channel_gateway.channels_accepted_on(row) is False
    row.prepaid_only = False
    # PR 3 review item 2: channels stay off on every private endpoint until both SDKs send merchant_pubkey.
    assert channel_gateway.channels_accepted_on(row) is False
    row.private_402_enabled = False
    row.prepaid_only = True
    assert channel_gateway.channels_accepted_on(row) is True


# ---------------------------------------------------------------- blind routing and header stripping


async def paid_private_call(
    client: httpx.AsyncClient,
    target: str,
    body: bytes,
    extra_headers: list[tuple[str, str]],
) -> httpx.Response:
    challenge = await get_debit_challenge(
        client, slug=target.split("/")[2].split("?")[0], path=target, method="POST", body=body
    )
    headers = [(HEADER_PREPAID_DEBIT, debit_header(challenge)), *extra_headers]
    return await client.post(target, content=body, headers=headers)


async def test_encrypted_call_is_routed_blind_with_exactly_one_gateway_request_target(
    client: httpx.AsyncClient, shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], upstream: Upstream
) -> None:
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.slug == "cheap")
            .values(upstream_headers_encrypted=encrypt_headers({"x-kasgate-request-target": "/from-merchant"}))
        )
        await session.commit()
    sealed = envelope_bytes(ct=b64url(b"\x0b" * 64))
    reply = envelope_bytes(epk=b64url(b"\x0c" * 32))
    upstream.handler = lambda _request: httpx.Response(
        200, content=reply, headers={ENCRYPTED: "1", "Content-Type": "application/kasgate-encrypted+json"}
    )
    await fund(client)
    response = await paid_private_call(
        client,
        "/p/cheap",
        sealed,
        [
            (ENCRYPTED, "1"),
            ("Content-Type", "application/kasgate-encrypted+json"),
            (TARGET, "/p/evil"),
            ("x-KASGATE-request-TARGET", "/p/evil2"),
            (INDEX, "7"),
            ("x-kasgate-private-index", "8"),
        ],
    )
    assert response.status_code == 200, response.text
    assert response.content == reply
    assert response.headers[ENCRYPTED] == "1"
    assert response.headers["content-type"] == "application/kasgate-encrypted+json"
    (forwarded,) = upstream.requests
    assert forwarded.content == sealed
    assert forwarded.headers.get_list(TARGET) == ["/p/cheap"]
    assert forwarded.headers.get_list(ENCRYPTED) == ["1"]
    assert forwarded.headers.get_list(INDEX) == []
    assert forwarded.headers["content-type"] == "application/kasgate-encrypted+json"


async def test_request_target_carries_the_raw_query(client: httpx.AsyncClient, shop: Seed, upstream: Upstream) -> None:
    await fund(client)
    response = await paid_private_call(client, "/p/cheap/a%20b?x=1&y=%2F", envelope_bytes(), [(ENCRYPTED, "1")])
    assert response.status_code == 200, response.text
    assert upstream.requests[-1].headers.get_list(TARGET) == ["/p/cheap/a%20b?x=1&y=%2F"]


async def test_private_headers_are_stripped_from_plain_requests_on_every_endpoint(
    client: httpx.AsyncClient, shop: Seed, upstream: Upstream
) -> None:
    await fund(client, slug="plain")
    for slug in ("plain", "cheap"):
        response = await paid_private_call(
            client,
            f"/p/{slug}",
            b"hello",
            [(ENCRYPTED, "yes"), (TARGET, "/p/evil"), ("X-KASGATE-REQUEST-TARGET", "/p/evil2"), (INDEX, "3")],
        )
        assert response.status_code == 200, response.text
        forwarded = upstream.requests[-1]
        assert forwarded.content == b"hello"
        assert forwarded.headers.get_list(TARGET) == []
        assert forwarded.headers.get_list(INDEX) == []
        assert forwarded.headers.get_list(ENCRYPTED) == []


# ---------------------------------------------------------------- logging and IP rules


async def test_encrypted_requests_log_no_body_and_no_ip_and_rate_limit_on_a_hash(
    client: httpx.AsyncClient, shop: Seed, redis: Any, caplog: pytest.LogCaptureFixture
) -> None:
    sealed_ct = b64url(b"\x0d" * 48)
    caplog.set_level(logging.DEBUG)
    async with make_asgi_client(client, CALLER_IP) as remote:
        for body in (envelope_bytes(ct=sealed_ct), envelope_bytes(ct=sealed_ct, v=2)):
            response = await remote.post("/p/cheap", content=body, headers={ENCRYPTED: "1"})
            assert response.status_code in {400, 402}
        keys = [key for key in await redis.keys(f"{RATE_LIMIT_KEY_PREFIX}*")]
        assert keys, "the unpaid limiter counted the encrypted requests"
        assert all(CALLER_IP not in key for key in keys)
        assert any(":iph:" in key for key in keys)
        assert CALLER_IP not in caplog.text
        assert sealed_ct not in caplog.text
        plain = await remote.get("/p/plain")
        assert plain.status_code == 402
        assert any(f"ip:{CALLER_IP}" in key for key in await redis.keys(f"{RATE_LIMIT_KEY_PREFIX}*"))


# ---------------------------------------------------------------- migration 0018 constraints


@pytest.mark.parametrize(
    "values",
    [
        {"private_pubkey": None},
        {"private_hd_xpub": None},
        {"private_pubkey": PUBKEY.upper()},
        {"private_hd_next_index": -1},
        {"private_hd_next_index": 2**31 + 1},
    ],
)
async def test_endpoint_private_constraints(
    shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], values: dict[str, Any]
) -> None:
    async with sessionmaker() as session:
        with pytest.raises(IntegrityError):
            await session.execute(update(Endpoint).where(Endpoint.slug == "cheap").values(**values))
            await session.flush()


async def test_exhausted_next_index_is_storable(shop: Seed, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    async with sessionmaker() as session:
        await session.execute(update(Endpoint).where(Endpoint.slug == "cheap").values(private_hd_next_index=2**31))
        await session.commit()
    assert (await stored(sessionmaker, "cheap")).private_hd_next_index == 2**31


# ---------------------------------------------------------------- every 402 of a prepaid_only private endpoint


async def test_quote_of_a_prepaid_only_private_endpoint_mirrors_private402(
    client: httpx.AsyncClient, shop: Seed
) -> None:
    response = await client.get("/v1/quote/cheap")
    assert response.status_code == 402, response.text
    assert HEADER_PAYMENT_REQUIRED not in response.headers
    assert response.json()["extensions"] == {"kasgate": {"private402": METADATA}}
    plain = await client.get("/v1/quote/plain")
    assert plain.status_code == 402 and "extensions" not in plain.json()


async def test_prepaid_challenge_insufficient_balance_402_mirrors_private402(
    client: httpx.AsyncClient, shop: Seed
) -> None:
    response = await client.post(
        "/v1/prepaid/challenge",
        json={
            "slug": "cheap",
            "payer_address": PAYER_ADDRESS,
            "method": "GET",
            "path": "/p/cheap",
            "body_hash": prepaid_body_hash(b""),
        },
    )
    assert response.status_code == 402, response.text
    assert response.json()["error"] == "insufficient_balance"
    assert response.json()["extensions"] == {"kasgate": {"private402": METADATA}}
    other = await client.post(
        "/v1/prepaid/challenge",
        json={
            "slug": "plain",
            "payer_address": PAYER_ADDRESS,
            "method": "GET",
            "path": "/p/plain",
            "body_hash": prepaid_body_hash(b""),
        },
    )
    assert other.status_code == 402 and "extensions" not in other.json()


# ---------------------------------------------------------------- low-order X25519 public keys

LOW_ORDER_POINTS = [
    "00" * 32,
    "01" + "00" * 31,
    "e0eb7a7c3b41b8ae1656e3faf19fc46ada098deb9c32b1fd866205165f49b800",
    "5f9c95bca3508c24b1d0b1559c83ef5b04445cc4581c8e86d8224eddd09f1157",
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
]
LOW_ORDER_POINTS += [point[:-2] + format(int(point[-2:], 16) | 0x80, "02x") for point in LOW_ORDER_POINTS]


@pytest.mark.parametrize("point", LOW_ORDER_POINTS)
def test_low_order_points_are_detected_and_really_yield_no_shared_secret(point: str) -> None:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey

    assert is_low_order_x25519(bytes.fromhex(point))
    with pytest.raises(ValueError):
        X25519PrivateKey.generate().exchange(X25519PublicKey.from_public_bytes(bytes.fromhex(point)))


def test_a_real_public_key_is_not_low_order() -> None:
    assert not is_low_order_x25519(bytes.fromhex(PUBKEY))
    with pytest.raises(ValueError):
        is_low_order_x25519(b"\x01" * 31)


@pytest.mark.parametrize("point", LOW_ORDER_POINTS)
async def test_create_and_update_reject_a_low_order_pubkey(
    client: httpx.AsyncClient, shop: Seed, sessionmaker: async_sessionmaker[AsyncSession], point: str
) -> None:
    auth = bearer(shop.api_key)
    created = await client.post("/v1/endpoints", json=endpoint_body(private_pubkey=point), headers=auth)
    assert created.status_code == 422, created.text
    assert "low-order" in created.text
    plain = await endpoint_id(sessionmaker, "plain")
    updated = await client.patch(f"/v1/endpoints/{plain}", json={"private_pubkey": point}, headers=auth)
    assert updated.status_code == 422, updated.text
    assert (await stored(sessionmaker, "plain")).private_pubkey is None
