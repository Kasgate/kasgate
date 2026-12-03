"""Channel-paid kasgate-receipt-v1 verification (header, trailer, lookup, and ChannelBuyer)."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from channels_support import PRICE, SLUG, FakeChain, FakeGateway
from conftest import FakeGateway as OnchainGateway
from test_channels_buyer import Env, open_channel

from kasgate_client import (
    ChannelBuyer,
    ChannelDeliveryReceipt,
    ChannelVoucherRejectedError,
    ConfigurationError,
    DeliveryReceipt,
    ReceiptInvalid,
    ReceiptMissing,
    verify_receipt,
)
from kasgate_client.channel_protocol import decode_voucher_header
from kasgate_client.receipt import (
    _GX,
    _GY,
    _N,
    CANONICAL_FIELDS,
    CHANNEL_CANONICAL_FIELDS,
    RECEIPT_TAG,
    _point_mul,
    jcs_dumps,
    normalize_request_target,
    request_sha256,
    tagged_hash,
)

FIXTURE_DIR = (
    Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "kasgate-receipt-v1"
)
ONCHAIN_BODY = (FIXTURE_DIR / "body").read_bytes()
ONCHAIN_RECEIPT = json.loads((FIXTURE_DIR / "receipt.json").read_text())
KEYPAIR = json.loads((FIXTURE_DIR / "keypair.json").read_text())
PUBKEY = KEYPAIR["pubkey"]
SECRET = bytes.fromhex(KEYPAIR["secret"])
WRONG_KEY = "11" * 32
BODY = b'{"ok":true,"source":"channel"}'
CHANNEL_ID = "ab" * 32
SEQUENCE = 3
SETTLED = 180_000_000
SETTLED_AT = "2026-12-03T09:15:00.000Z"
REQUEST_METHOD = "GET"
REQUEST_TARGET = "/p/kas-price"
REQUEST_BODY = b""
REQUEST_SHA = request_sha256(REQUEST_METHOD, REQUEST_TARGET, REQUEST_BODY)
BIND = {
    "channel_id": CHANNEL_ID,
    "sequence": SEQUENCE,
    "settled_sompi": SETTLED,
    "request_method": REQUEST_METHOD,
    "request_target": REQUEST_TARGET,
    "request_body": REQUEST_BODY,
}


def schnorr_sign(secret: bytes, message: bytes, aux: bytes = bytes(32)) -> bytes:
    """BIP-340 sign of a 32-byte message. Test helper only; uses the fixture secret."""
    d0 = int.from_bytes(secret, "big")
    point = _point_mul((_GX, _GY), d0)
    if point is None:
        raise ValueError("invalid secret")
    d = d0 if (point[1] % 2 == 0) else (_N - d0)
    px = point[0].to_bytes(32, "big")
    tweak = bytes(
        a ^ b
        for a, b in zip(
            d.to_bytes(32, "big"), tagged_hash("BIP0340/aux", aux), strict=True
        )
    )
    k0 = int.from_bytes(tagged_hash("BIP0340/nonce", tweak + px + message), "big") % _N
    if k0 == 0:
        raise ValueError("zero nonce")
    rpoint = _point_mul((_GX, _GY), k0)
    if rpoint is None:
        raise ValueError("nonce at infinity")
    k = k0 if (rpoint[1] % 2 == 0) else (_N - k0)
    rx = rpoint[0].to_bytes(32, "big")
    e = int.from_bytes(tagged_hash("BIP0340/challenge", rx + px + message), "big") % _N
    sig = rx + ((k + e * d) % _N).to_bytes(32, "big")
    return sig


def channel_fields(
    *,
    body: bytes = BODY,
    channel_id: str = CHANNEL_ID,
    sequence: int = SEQUENCE,
    settled_sompi: int = SETTLED,
    endpoint_slug: str = "kas-price",
    key_id: str = PUBKEY,
    settled_at: str = SETTLED_AT,
    response_status: int = 200,
    request_sha256: str = REQUEST_SHA,
) -> dict[str, str | int]:
    return {
        "channel_id": channel_id,
        "endpoint_slug": endpoint_slug,
        "key_id": key_id,
        "payment_kind": "channel",
        "request_sha256": request_sha256,
        "response_sha256": hashlib.sha256(body).hexdigest(),
        "response_status": response_status,
        "scheme": "kasgate-receipt-v1",
        "sequence": sequence,
        "settled_at": settled_at,
        "settled_sompi": settled_sompi,
    }


def sign_channel_receipt(
    fields: dict[str, str | int] | None = None, *, secret: bytes = SECRET
) -> dict[str, str | int]:
    payload = dict(fields or channel_fields())
    payload.pop("gateway_signature", None)
    signed = {name: payload[name] for name in CHANNEL_CANONICAL_FIELDS}
    prehash = tagged_hash(RECEIPT_TAG, jcs_dumps(signed))
    payload["gateway_signature"] = schnorr_sign(secret, prehash).hex()
    return payload


def encode_receipt(payload: dict[str, str | int]) -> str:
    return base64.b64encode(jcs_dumps(payload)).decode("ascii")


SIGNED = sign_channel_receipt()


def test_on_chain_canonical_fields_and_fixture_stay_byte_identical() -> None:
    assert CANONICAL_FIELDS == (
        "endpoint_slug",
        "key_id",
        "request_sha256",
        "response_sha256",
        "response_status",
        "scheme",
        "settled_at",
        "txid",
    )
    parsed = DeliveryReceipt.model_validate(ONCHAIN_RECEIPT)
    expected = {name: ONCHAIN_RECEIPT[name] for name in CANONICAL_FIELDS}
    assert jcs_dumps(parsed.canonical_dict()) == jcs_dumps(expected)
    again = verify_receipt(ONCHAIN_RECEIPT, ONCHAIN_BODY, PUBKEY)
    assert isinstance(again, DeliveryReceipt)
    assert again.txid == ONCHAIN_RECEIPT["txid"]
    assert not hasattr(again, "payment_kind") or not isinstance(
        again, ChannelDeliveryReceipt
    )


def test_valid_channel_receipt_verifies_against_the_voucher() -> None:
    parsed = verify_receipt(
        SIGNED,
        BODY,
        PUBKEY,
        **BIND,
    )
    assert isinstance(parsed, ChannelDeliveryReceipt)
    assert parsed.payment_kind == "channel"
    assert parsed.channel_id == CHANNEL_ID
    assert parsed.sequence == SEQUENCE
    assert parsed.settled_sompi == SETTLED
    assert parsed.request_sha256 == REQUEST_SHA
    assert "txid" not in parsed.canonical_dict()


def test_bare_verify_receipt_rejects_a_channel_receipt() -> None:
    with pytest.raises(ReceiptInvalid, match="requires channel_id"):
        verify_receipt(SIGNED, BODY, PUBKEY)


def test_payment_kind_dropped_is_rejected() -> None:
    tampered = dict(SIGNED)
    del tampered["payment_kind"]
    with pytest.raises(ReceiptInvalid):
        verify_receipt(tampered, BODY, PUBKEY)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("channel_id", "cd" * 32),
        ("sequence", SEQUENCE + 1),
        ("settled_sompi", SETTLED + 1),
    ),
)
def test_swapped_channel_binding_is_rejected(field: str, value: str | int) -> None:
    expected = dict(BIND)
    # A changed signed field fails the signature, even before the voucher check.
    tampered = dict(SIGNED)
    tampered[field] = value
    with pytest.raises(ReceiptInvalid):
        verify_receipt(tampered, BODY, PUBKEY, **expected)
    # A valid signature over the wrong binding still fails the voucher check.
    other = sign_channel_receipt(channel_fields(**{field: value}))  # type: ignore[arg-type]
    with pytest.raises(ReceiptInvalid, match=field):
        verify_receipt(other, BODY, PUBKEY, **expected)


def test_changed_body_is_rejected() -> None:
    with pytest.raises(ReceiptInvalid, match="response_sha256"):
        verify_receipt(
            SIGNED,
            bytes([BODY[0] ^ 1]) + BODY[1:],
            PUBKEY,
            **BIND,
        )


def test_txid_present_is_rejected() -> None:
    tampered = dict(SIGNED)
    tampered["txid"] = "aa" * 32
    with pytest.raises(ReceiptInvalid, match="txid"):
        verify_receipt(
            tampered,
            BODY,
            PUBKEY,
            **BIND,
        )


def test_wrong_key_is_rejected() -> None:
    with pytest.raises(ReceiptInvalid):
        verify_receipt(
            SIGNED,
            BODY,
            WRONG_KEY,
            **BIND,
        )


def test_expired_key_id_is_rejected() -> None:
    keys = [
        {
            "key_id": PUBKEY,
            "pubkey": PUBKEY,
            "valid_from": "2026-01-01T00:00:00.000Z",
            "valid_until": "2026-12-03T09:15:00.000Z",
        }
    ]
    with pytest.raises(ReceiptInvalid, match="validity window"):
        verify_receipt(
            SIGNED,
            BODY,
            keys,
            **BIND,
        )


def test_published_key_set_is_accepted_for_a_channel_receipt() -> None:
    parsed = verify_receipt(
        SIGNED,
        BODY,
        [
            {
                "key_id": PUBKEY,
                "pubkey": PUBKEY,
                "valid_from": "2026-01-01T00:00:00.000Z",
                "valid_until": None,
            }
        ],
        **BIND,
    )
    assert parsed.key_id == PUBKEY


def test_get_with_query_binds_request_sha256() -> None:
    method, target, body = "GET", "/p/weather?city=hanoi", b""
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256(method, target, body))
    )
    parsed = verify_receipt(
        receipt,
        BODY,
        PUBKEY,
        channel_id=CHANNEL_ID,
        sequence=SEQUENCE,
        settled_sompi=SETTLED,
        request_method=method,
        request_target=target,
        request_body=body,
    )
    assert parsed.request_sha256 == request_sha256(method, target, body)


def test_post_with_body_binds_request_sha256() -> None:
    method, target, body = "POST", "/p/weather", b'{"q":1}'
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256(method, target, body))
    )
    parsed = verify_receipt(
        receipt,
        BODY,
        PUBKEY,
        channel_id=CHANNEL_ID,
        sequence=SEQUENCE,
        settled_sompi=SETTLED,
        request_method=method,
        request_target=target,
        request_body=body,
    )
    assert parsed.request_sha256 == request_sha256(method, target, body)


def test_trailing_empty_query_hashes_like_the_gateway() -> None:
    assert normalize_request_target("/p/foo?") == "/p/foo"
    assert request_sha256("GET", "/p/foo?", b"") == request_sha256("GET", "/p/foo", b"")
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256("GET", "/p/foo", b""))
    )
    parsed = verify_receipt(
        receipt,
        BODY,
        PUBKEY,
        channel_id=CHANNEL_ID,
        sequence=SEQUENCE,
        settled_sompi=SETTLED,
        request_method="GET",
        request_target="/p/foo?",
        request_body=b"",
    )
    assert parsed.request_sha256 == request_sha256("GET", "/p/foo", b"")


def test_query_a_equals_1_is_kept() -> None:
    method, target, body = "GET", "/p/foo?a=1", b""
    assert normalize_request_target(target) == target
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256(method, target, body))
    )
    parsed = verify_receipt(
        receipt,
        BODY,
        PUBKEY,
        channel_id=CHANNEL_ID,
        sequence=SEQUENCE,
        settled_sompi=SETTLED,
        request_method=method,
        request_target=target,
        request_body=body,
    )
    assert parsed.request_sha256 == request_sha256(method, target, body)
    assert parsed.request_sha256 != request_sha256("GET", "/p/foo", b"")


def test_tampered_request_body_is_rejected() -> None:
    method, target, body = "POST", "/p/weather", b'{"q":1}'
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256(method, target, body))
    )
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(
            receipt,
            BODY,
            PUBKEY,
            channel_id=CHANNEL_ID,
            sequence=SEQUENCE,
            settled_sompi=SETTLED,
            request_method=method,
            request_target=target,
            request_body=b'{"q":2}',
        )


def test_different_path_or_query_is_rejected() -> None:
    method, target, body = "GET", "/p/weather?city=hanoi", b""
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256(method, target, body))
    )
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(
            receipt,
            BODY,
            PUBKEY,
            channel_id=CHANNEL_ID,
            sequence=SEQUENCE,
            settled_sompi=SETTLED,
            request_method=method,
            request_target="/p/weather?city=saigon",
            request_body=body,
        )
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(
            receipt,
            BODY,
            PUBKEY,
            channel_id=CHANNEL_ID,
            sequence=SEQUENCE,
            settled_sompi=SETTLED,
            request_method=method,
            request_target="/p/other?city=hanoi",
            request_body=body,
        )


def test_swapped_method_is_rejected() -> None:
    receipt = sign_channel_receipt(
        channel_fields(request_sha256=request_sha256("GET", "/p/weather", b""))
    )
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(
            receipt,
            BODY,
            PUBKEY,
            channel_id=CHANNEL_ID,
            sequence=SEQUENCE,
            settled_sompi=SETTLED,
            request_method="POST",
            request_target="/p/weather",
            request_body=b"",
        )


def test_receipt_replayed_from_a_different_request_is_rejected() -> None:
    first = request_sha256("GET", "/p/weather?city=hanoi", b"")
    second_method, second_target, second_body = "POST", "/p/weather", b'{"q":1}'
    receipt = sign_channel_receipt(channel_fields(request_sha256=first))
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(
            receipt,
            BODY,
            PUBKEY,
            channel_id=CHANNEL_ID,
            sequence=SEQUENCE,
            settled_sompi=SETTLED,
            request_method=second_method,
            request_target=second_target,
            request_body=second_body,
        )


def test_uppercase_request_sha256_is_rejected() -> None:
    tampered = dict(SIGNED)
    tampered["request_sha256"] = REQUEST_SHA.upper()
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(tampered, BODY, PUBKEY, **BIND)


def test_missing_request_sha256_is_rejected() -> None:
    tampered = dict(SIGNED)
    del tampered["request_sha256"]
    with pytest.raises(ReceiptInvalid, match="request_sha256"):
        verify_receipt(tampered, BODY, PUBKEY, **BIND)


def test_channel_receipt_without_request_bind_is_rejected() -> None:
    with pytest.raises(ReceiptInvalid, match="request_method"):
        verify_receipt(
            SIGNED,
            BODY,
            PUBKEY,
            channel_id=CHANNEL_ID,
            sequence=SEQUENCE,
            settled_sompi=SETTLED,
        )


# ------------------------------------------------------------------------------------------- ChannelBuyer


class ReceiptGateway(FakeGateway):
    """FakeGateway plus an X-KasGate-Receipt header, trailer, or lookup row."""

    def __init__(
        self,
        chain: FakeChain,
        price: int = PRICE,
        *,
        mode: str = "header",
        lookup_status: int = 200,
        mutate: Callable[[dict[str, str | int]], dict[str, str | int]] | None = None,
    ) -> None:
        super().__init__(chain, price)
        self.mode = mode
        self.lookup_status = lookup_status
        self.mutate = mutate
        self.store: dict[str, dict[str, str | int]] = {}

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), timeout=5.0
        )

    async def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/v1/receipts/"):
            self.requests.append(request)
            receipt_id = path[len("/v1/receipts/") :]
            from urllib.parse import unquote

            receipt_id = unquote(receipt_id)
            if self.lookup_status == 404:
                return httpx.Response(404, json={"error": "receipt_not_found"})
            if self.lookup_status != 200:
                return httpx.Response(
                    self.lookup_status, json={"error": "service_unavailable"}
                )
            payload = self.store.get(receipt_id)
            if payload is None:
                return httpx.Response(404, json={"error": "receipt_not_found"})
            return httpx.Response(200, json=payload)
        return await super().handle(request)

    async def _paid(self, request: httpx.Request) -> httpx.Response:
        response = await super()._paid(request)
        if response.status_code != 200:
            return response
        header = request.headers.get("X-KasGate-Channel-Voucher")
        if header is None:
            return response
        voucher = decode_voucher_header(header)
        payload = sign_channel_receipt(
            channel_fields(
                body=response.content,
                channel_id=voucher.covenant_id,
                sequence=voucher.sequence,
                settled_sompi=voucher.settled_sompi,
                endpoint_slug=SLUG,
                request_sha256=request_sha256(
                    request.method,
                    request.url.raw_path.decode("latin-1"),
                    request.content or b"",
                ),
            )
        )
        if self.mutate is not None:
            payload = self.mutate(payload)
        self.store[f"channel:{voucher.covenant_id}:{voucher.sequence}"] = payload
        encoded = encode_receipt(payload)
        if self.mode == "header":
            headers = httpx.Headers(response.headers)
            headers["X-KasGate-Receipt"] = encoded
            return httpx.Response(200, headers=headers, content=response.content)
        if self.mode == "trailer":
            trailed = httpx.Response(200, content=response.content)
            trailed.extensions["http_trailers"] = httpx.Headers(
                {"X-KasGate-Receipt": encoded}
            )
            return trailed
        if self.mode == "disagree":
            other = sign_channel_receipt(
                channel_fields(
                    body=response.content,
                    channel_id=voucher.covenant_id,
                    sequence=voucher.sequence,
                    settled_sompi=voucher.settled_sompi + 1,
                    endpoint_slug=SLUG,
                )
            )
            headers = httpx.Headers(response.headers)
            headers["X-KasGate-Receipt"] = encoded
            disagreed = httpx.Response(200, headers=headers, content=response.content)
            disagreed.extensions["http_trailers"] = httpx.Headers(
                {"X-KasGate-Receipt": encode_receipt(other)}
            )
            return disagreed
        # lookup or missing: no in-band receipt
        return httpx.Response(200, content=response.content)


class ReceiptEnv(Env):
    def __init__(
        self,
        tmp_path: Path,
        *,
        mode: str = "header",
        lookup_status: int = 200,
        mutate: Callable[[dict[str, str | int]], dict[str, str | int]] | None = None,
        **buyer_kwargs: object,
    ) -> None:
        self.chain = FakeChain()
        self.chain.fund_wallet()
        self.gw = ReceiptGateway(
            self.chain, PRICE, mode=mode, lookup_status=lookup_status, mutate=mutate
        )
        self.state_dir = tmp_path / "state"
        self.kwargs = buyer_kwargs
        self.buyer = self.make()


def verifying(**kwargs: object) -> dict[str, object]:
    return {
        "verify_receipt": True,
        "receipt_signing_pubkey": PUBKEY,
        **kwargs,
    }


URL = "/v1/proxy/demo/echo"


@pytest.mark.asyncio
async def test_channel_buyer_verifies_receipt_from_the_header(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="header", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "GET", URL)
    assert response.status_code == 200
    assert not any("/v1/receipts/" in str(req.url) for req in env.gw.requests)


@pytest.mark.asyncio
async def test_channel_buyer_binds_request_sha256_for_get_with_query(
    tmp_path: Path,
) -> None:
    env = ReceiptEnv(tmp_path, mode="header", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "GET", URL + "?city=hanoi")
    assert response.status_code == 200
    stored = next(iter(env.gw.store.values()))
    assert stored["request_sha256"] == request_sha256("GET", URL + "?city=hanoi", b"")


@pytest.mark.asyncio
async def test_channel_buyer_drops_a_trailing_empty_query_like_the_gateway(
    tmp_path: Path,
) -> None:
    env = ReceiptEnv(tmp_path, mode="header", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "GET", URL + "?")
    assert response.status_code == 200
    stored = next(iter(env.gw.store.values()))
    assert stored["request_sha256"] == request_sha256("GET", URL, b"")
    assert stored["request_sha256"] == request_sha256("GET", URL + "?", b"")


@pytest.mark.asyncio
async def test_channel_buyer_keeps_query_a_equals_1(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="header", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "GET", URL + "?a=1")
    assert response.status_code == 200
    stored = next(iter(env.gw.store.values()))
    assert stored["request_sha256"] == request_sha256("GET", URL + "?a=1", b"")
    assert stored["request_sha256"] != request_sha256("GET", URL, b"")


@pytest.mark.asyncio
async def test_channel_buyer_binds_request_sha256_for_post_with_body(
    tmp_path: Path,
) -> None:
    env = ReceiptEnv(tmp_path, mode="header", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "POST", URL, content=b'{"q":1}')
    assert response.status_code == 200
    stored = next(iter(env.gw.store.values()))
    assert stored["request_sha256"] == request_sha256("POST", URL, b'{"q":1}')


@pytest.mark.asyncio
async def test_channel_buyer_verifies_receipt_from_the_trailer(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="trailer", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "GET", URL)
    assert response.status_code == 200
    assert not any("/v1/receipts/" in str(req.url) for req in env.gw.requests)


@pytest.mark.asyncio
async def test_channel_buyer_verifies_receipt_from_the_lookup(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="lookup", **verifying())
    cid = await open_channel(env)
    response = await env.buyer.call(cid, "GET", URL)
    assert response.status_code == 200
    looked = [req for req in env.gw.requests if "/v1/receipts/" in str(req.url)]
    assert looked
    assert f"channel:{cid}:1" in httpx.URL(
        str(looked[0].url)
    ).path or f"channel%3A{cid}%3A1" in str(looked[0].url)


@pytest.mark.asyncio
async def test_channel_buyer_missing_receipt_fails(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="lookup", lookup_status=404, **verifying())
    cid = await open_channel(env)
    with pytest.raises(ReceiptMissing):
        await env.buyer.call(cid, "GET", URL)
    # The voucher was already committed; local state advanced.
    assert env.buyer.state(cid).last_sequence == 1


@pytest.mark.asyncio
async def test_channel_buyer_invalid_receipt_fails(tmp_path: Path) -> None:
    def drop_kind(payload: dict[str, str | int]) -> dict[str, str | int]:
        out = dict(payload)
        out.pop("payment_kind")
        return out

    env = ReceiptEnv(tmp_path, mode="header", mutate=drop_kind, **verifying())
    cid = await open_channel(env)
    with pytest.raises(ReceiptInvalid):
        await env.buyer.call(cid, "GET", URL)


@pytest.mark.asyncio
async def test_channel_buyer_lookup_503_fails(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="lookup", lookup_status=503, **verifying())
    cid = await open_channel(env)
    with pytest.raises(ReceiptInvalid, match="503"):
        await env.buyer.call(cid, "GET", URL)
    assert env.buyer.state(cid).last_sequence == 1


@pytest.mark.asyncio
async def test_channel_buyer_402_fails(tmp_path: Path) -> None:
    env = ReceiptEnv(tmp_path, mode="header", **verifying())
    cid = await open_channel(env)
    env.gw.force_reject = (
        402,
        {
            "error": "channel_payment_rejected",
            "reason": "channels_disabled",
            "message": "off",
        },
    )
    with pytest.raises(ChannelVoucherRejectedError, match="channels_disabled"):
        await env.buyer.call(cid, "GET", URL)
    assert env.buyer.state(cid).last_sequence == 0
    assert env.buyer.state(cid).pending is None


def test_verify_receipt_requires_a_key(tmp_path: Path) -> None:
    chain = FakeChain()
    gw = ReceiptGateway(chain)
    with pytest.raises(ConfigurationError, match="receipt_signing_pubkey"):
        ChannelBuyer(
            "b7e151628aed2a6abf7158809cf4f3c762e7160f38b4da56a784d9045190cfef",
            "http://gw.test",
            chain=chain,
            http_client=gw.client(),
            state_dir=tmp_path / "state",
            verify_receipt=True,
        )


@pytest.mark.asyncio
async def test_channel_buyer_rejects_disagreeing_header_and_trailer(
    tmp_path: Path,
) -> None:
    env = ReceiptEnv(tmp_path, mode="disagree", **verifying())
    cid = await open_channel(env)
    with pytest.raises(ReceiptInvalid, match="disagree"):
        await env.buyer.call(cid, "GET", URL)


# ------------------------------------------------------------------------------------------- on-chain client cross-kind


def _onchain_payment_response(parsed: dict) -> str:
    from kasgate_client import PaymentResponse

    return PaymentResponse(
        txId=parsed["signature"].txId,
        network="kaspa:testnet-10",
        usdValueAtSettlement="1.23456789",
    ).to_header()


def _onchain_paid(
    content: bytes, *, header: str | None = None, trailer: str | None = None
):
    def handler(_request: httpx.Request, parsed: dict) -> httpx.Response:
        headers = {"PAYMENT-RESPONSE": _onchain_payment_response(parsed)}
        if header is not None:
            headers["X-KasGate-Receipt"] = header
        response = httpx.Response(200, headers=headers, content=content)
        if trailer is not None:
            response.extensions["http_trailers"] = httpx.Headers(
                {"X-KasGate-Receipt": trailer}
            )
        return response

    return handler


class _ChannelLookupOnchain(OnchainGateway):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v1/receipts/"):
            self.requests.append(request)
            return httpx.Response(200, json=SIGNED)
        return super().__call__(request)


@pytest.mark.asyncio
async def test_onchain_client_rejects_a_channel_receipt_in_the_header(
    make_client,
) -> None:
    gateway = OnchainGateway()
    gateway.paid_handler = _onchain_paid(BODY, header=encode_receipt(SIGNED))
    with pytest.raises(ReceiptInvalid):
        await make_client(
            gateway,
            use_free_trials=False,
            verify_receipt=True,
            receipt_signing_pubkey=PUBKEY,
        ).get("/p/kas-price")


@pytest.mark.asyncio
async def test_onchain_client_rejects_a_channel_receipt_in_the_trailer(
    make_client,
) -> None:
    gateway = OnchainGateway()
    gateway.paid_handler = _onchain_paid(BODY, trailer=encode_receipt(SIGNED))
    with pytest.raises(ReceiptInvalid):
        await make_client(
            gateway,
            use_free_trials=False,
            verify_receipt=True,
            receipt_signing_pubkey=PUBKEY,
        ).get("/p/kas-price")


@pytest.mark.asyncio
async def test_onchain_client_rejects_a_channel_receipt_from_lookup(
    make_client,
) -> None:
    gateway = _ChannelLookupOnchain()
    gateway.paid_handler = _onchain_paid(BODY)
    with pytest.raises(ReceiptInvalid):
        await make_client(
            gateway,
            use_free_trials=False,
            verify_receipt=True,
            receipt_signing_pubkey=PUBKEY,
        ).get("/p/kas-price")
