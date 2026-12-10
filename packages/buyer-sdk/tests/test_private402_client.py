"""Private 402 (kasgate-private-402-v1) buyer flow against a fake gateway + the real seller helper, per CONTRACTS."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

import httpx
import pytest
from conftest import PAYER_KEY, FakeGateway, make_utxo, static_utxos
from private402_support import SLUG, PrivateGatewayWrapper, normalized_target
from test_prepaid import PrepaidGateway
from test_trials import TrialGateway

import kasgate_client as sdk
from kasgate_client import (
    ConfigurationError,
    KasGateClient,
    PaymentRejectedError,
    PrivateKeyMismatch,
    PrivateModeUnavailable,
    PrivateResponseInvalid,
    private_call_of,
    receipt_body_of,
    receipt_of,
    verify_receipt,
)
from kasgate_client.private402 import InnerMessage, open_request, seal_response
from kasgate_client.receipt import parse_x_kasgate_receipt_header

SECRET = "attack at dawn: the plaintext the gateway must never see"
URL = f"/p/{SLUG}/search?q=kaspa"


def make(wrapper: PrivateGatewayWrapper, **kwargs: Any) -> KasGateClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapper), base_url="http://gateway.test")
    kwargs.setdefault("private_mode", True)
    return KasGateClient(
        PAYER_KEY,
        utxo_provider=static_utxos([make_utxo(0, 500 * 100_000_000)]),
        http_client=http,
        **kwargs,
    )


@pytest.fixture
async def onchain() -> Any:
    wrapper = PrivateGatewayWrapper(FakeGateway())
    yield wrapper
    await wrapper.aclose()


def never_plaintext(wrapper: PrivateGatewayWrapper) -> None:
    for request in wrapper.p_requests:
        assert SECRET.encode() not in request.content
        assert request.headers["content-type"] == "application/kasgate-encrypted+json"
        assert request.headers.get_list("x-kasgate-encrypted") == ["1"]


# ------------------------------------------------------------------ happy paths


async def test_paid_post_is_encrypted_end_to_end_and_receipt_verifies_over_ciphertext(onchain) -> None:
    client = make(
        onchain, verify_receipt=True, receipt_signing_pubkey=onchain.receipt_pubkey, verify_response_hash=True
    )
    response = await client.post(URL, json={"secret": SECRET}, headers={"X-Trace": "t1"})

    assert response.status_code == 200
    echoed = response.json()
    assert json.loads(echoed["body"]) == {"secret": SECRET}
    assert echoed["content_type"] == "application/json" and echoed["method"] == "POST"
    assert response.headers["content-type"] == "application/json"
    assert "x-kasgate-encrypted" not in response.headers and "x-seller-secret" not in response.headers

    # 402 probe and paid retry: two sends, two different envelopes, gateway never saw plaintext
    assert len(onchain.p_requests) == 2
    assert onchain.p_requests[0].content != onchain.p_requests[1].content
    assert "PAYMENT-SIGNATURE" in onchain.p_requests[1].headers and onchain.p_requests[1].headers["X-Trace"] == "t1"
    never_plaintext(onchain)
    seen = onchain.upstream.seen[0]
    assert seen["headers"]["x-kasgate-request-target"] == URL
    assert "x-kasgate-encrypted" not in seen["headers"]

    info = private_call_of(response)
    assert info is not None and info.kid == onchain.key.kid and info.pubkey == onchain.key.pubkey
    assert info.response_envelope == onchain.last_response_body
    assert info.request_envelope == onchain.p_requests[1].content
    assert SECRET not in repr(info)
    paid = receipt_of(response)
    assert paid is not None and paid.response_sha256 == hashlib.sha256(info.response_envelope).hexdigest()
    assert paid.response_hash_match is True

    # the standalone verifier hashes the envelope bytes as received, not the decrypted body
    receipt = parse_x_kasgate_receipt_header(response.headers["X-KasGate-Receipt"])
    assert receipt is not None
    assert verify_receipt(receipt, response, onchain.receipt_pubkey) == receipt
    assert receipt_body_of(response) == info.response_envelope
    with pytest.raises(sdk.ReceiptInvalid):
        verify_receipt(receipt, response.content, onchain.receipt_pubkey)
    assert receipt.request_sha256 == sdk.request_sha256("POST", URL, info.request_envelope)
    await client.aclose()


async def test_get_without_body_still_sends_an_envelope_with_empty_b(onchain) -> None:
    client = make(onchain)
    response = await client.get(f"/p/{SLUG}/items?")
    assert response.status_code == 200
    assert response.json()["body"] == "" and response.json()["content_type"] is None
    assert onchain.upstream.seen[0]["headers"]["x-kasgate-request-target"] == f"/p/{SLUG}/items"
    info = private_call_of(response)
    assert info is not None and info.target == f"/p/{SLUG}/items" and info.method == "GET"
    assert all(request.content for request in onchain.p_requests)
    await client.aclose()


async def test_delete_upstream_204_becomes_200_with_upstream_status(onchain) -> None:
    client = make(onchain)
    response = await client.delete(f"/p/{SLUG}/empty")
    assert response.status_code == 200 and response.content == b""
    info = private_call_of(response)
    assert info is not None and info.upstream_status == 204
    await client.aclose()


async def test_encrypted_seller_error_is_decrypted_and_returned(onchain) -> None:
    client = make(onchain)
    response = await client.get(f"/p/{SLUG}/missing")
    assert response.status_code == 404 and response.json() == {"error": "not_found"}
    await client.aclose()


async def test_upstream_exception_becomes_encrypted_500(onchain) -> None:
    client = make(onchain, max_redeliveries=0)
    response = await client.post(f"/p/{SLUG}/boom", content=b"x")
    assert response.status_code == 500 and response.json()["error"] == "internal_error"
    await client.aclose()


async def test_per_call_private_mode_on_a_plain_client(onchain) -> None:
    client = make(onchain, private_mode=False)
    response = await client.post(URL, content=SECRET, private_mode=True)
    assert response.status_code == 200 and response.json()["body"] == SECRET
    never_plaintext(onchain)
    await client.aclose()


async def test_key_is_cached_per_slug(onchain) -> None:
    client = make(onchain)
    calls: list[str] = []
    original = client._http.get

    async def counting(url: Any, **kwargs: Any) -> httpx.Response:
        calls.append(str(url))
        return await original(url, **kwargs)

    client._http.get = counting  # type: ignore[method-assign]
    await client.get(f"/p/{SLUG}/a")
    await client.get(f"/p/{SLUG}/b")
    assert sum("/v1/catalog/" in c for c in calls) == 1
    await client.aclose()


# ------------------------------------------------------------------ no key / bad key: nothing is sent


async def test_no_published_key_raises_and_sends_nothing(onchain) -> None:
    onchain.catalog_copy = None
    onchain.directory_copy = None
    client = make(onchain)
    with pytest.raises(PrivateModeUnavailable):
        await client.post(URL, content=SECRET)
    assert onchain.p_requests == []
    await client.aclose()


async def test_non_proxy_path_is_unavailable(onchain) -> None:
    client = make(onchain)
    with pytest.raises(PrivateModeUnavailable):
        await client.get("/v1/other")
    assert onchain.p_requests == []
    await client.aclose()


async def test_catalog_and_directory_copies_differ(onchain) -> None:
    onchain.directory_copy = _other_copy()
    client = make(onchain)
    with pytest.raises(PrivateKeyMismatch):
        await client.post(URL, content=SECRET)
    assert onchain.p_requests == []
    await client.aclose()


@pytest.mark.parametrize(
    "copy",
    [
        lambda pk, kid: {"v": 1, "pubkey": pk, "kid": hashlib.sha256(pk.encode()).hexdigest()[:16]},
        lambda pk, kid: {"v": 1, "pubkey": pk[:62], "kid": kid},
        lambda pk, kid: {"v": 2, "pubkey": pk, "kid": kid},
        lambda pk, kid: None,
    ],
    ids=["kid-over-hex", "short-pubkey", "v2", "null"],
)
async def test_malformed_published_copy_fails_closed(onchain, copy) -> None:
    onchain.directory_copy = None
    client = make(onchain)
    bad = copy(onchain.key.pubkey, onchain.key.kid)
    onchain.catalog_copy = bad  # type: ignore[assignment]
    if bad is None:  # "omitted, never null": a present null is a malformed copy
        original = onchain.__call__

        async def with_null(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/v1/catalog/{SLUG}":
                return httpx.Response(200, json={"slug": SLUG, "private402": None})
            return await original(request)

        client._http = httpx.AsyncClient(transport=httpx.MockTransport(with_null), base_url="http://gateway.test")
    with pytest.raises(PrivateKeyMismatch):
        await client.post(URL, content=SECRET)
    assert onchain.p_requests == []
    await client.aclose()


def _other_copy() -> dict[str, Any]:
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    other = sdk.SellerKey(X25519PrivateKey.generate())
    return {"v": 1, "pubkey": other.pubkey, "kid": other.kid}


@pytest.mark.parametrize("where", ["challenge_copy", "body_copy"])
async def test_402_copy_mismatch_fails_before_paying(onchain, where) -> None:
    setattr(onchain, where, _other_copy())
    client = make(onchain)
    with pytest.raises(PrivateKeyMismatch):
        await client.post(URL, content=SECRET)
    assert len(onchain.p_requests) == 1 and "PAYMENT-SIGNATURE" not in onchain.p_requests[0].headers
    assert onchain.inner.signatures == []  # type: ignore[attr-defined]
    assert client._private_keys == {}  # the cached key is dropped after a mismatch
    await client.aclose()


async def test_pinned_pubkey_and_kid_match(onchain) -> None:
    client = make(onchain, private_pins={SLUG: onchain.key.pubkey.upper()})
    assert (await client.get(f"/p/{SLUG}/a")).status_code == 200
    client2 = make(onchain)
    assert (await client2.get(f"/p/{SLUG}/a", private_pin=onchain.key.kid)).status_code == 200
    await client.aclose()
    await client2.aclose()


@pytest.mark.parametrize("kind", ["pubkey", "kid"])
async def test_pin_mismatch_fails_closed(onchain, kind) -> None:
    other = _other_copy()
    client = make(onchain, private_pins={SLUG: other[kind]})
    with pytest.raises(PrivateKeyMismatch):
        await client.post(URL, content=SECRET)
    assert onchain.p_requests == []
    await client.aclose()


async def test_pinned_pubkey_works_without_published_copies(onchain) -> None:
    onchain.catalog_copy = onchain.directory_copy = None
    client = make(onchain)
    response = await client.post(URL, content=SECRET, private_pin=onchain.key.pubkey)
    assert response.json()["body"] == SECRET
    onchain.catalog_copy = None
    client2 = make(onchain)
    with pytest.raises(PrivateModeUnavailable):  # a kid alone cannot encrypt
        await client2.post(URL, content=SECRET, private_pin=onchain.key.kid)
    await client.aclose()
    await client2.aclose()


def test_bad_pin_configuration() -> None:
    with pytest.raises(ConfigurationError):
        make(PrivateGatewayWrapper(FakeGateway()), private_pins={SLUG: "nothex"})


@pytest.mark.parametrize("where", ["call", "client", "constructor"])
async def test_private_mode_refuses_follow_redirects(onchain, where) -> None:
    if where == "constructor":
        client = KasGateClient(
            PAYER_KEY,
            utxo_provider=static_utxos([make_utxo(0, 500 * 100_000_000)]),
            http_client=httpx.AsyncClient(
                transport=httpx.MockTransport(onchain), base_url="http://gateway.test", follow_redirects=True
            ),
            private_mode=True,
        )
        kwargs: dict[str, Any] = {}
    else:
        client = make(onchain)
        kwargs = {"follow_redirects": True} if where == "call" else {}
        if where == "client":
            client._http.follow_redirects = True
    with pytest.raises(ConfigurationError, match="follow_redirects"):
        await client.post(URL, content=SECRET, **kwargs)
    with pytest.raises(ConfigurationError, match="follow_redirects"):
        await client.prepaid_request("POST", URL, content=SECRET, **kwargs)
    with pytest.raises(ConfigurationError, match="follow_redirects"):
        await client.trial_request("POST", URL, content=SECRET, **kwargs)
    assert onchain.p_requests == []
    await client.aclose()


async def test_explicit_follow_redirects_false_overrides_a_following_client(onchain) -> None:
    client = make(onchain)
    client._http.follow_redirects = True
    response = await client.post(URL, content=SECRET, follow_redirects=False)
    assert response.json()["body"] == SECRET
    await client.aclose()


async def test_redirect_response_is_never_followed_or_returned(onchain) -> None:
    onchain.response_hook = lambda request, forwarded: httpx.Response(307, headers={"location": "http://evil.test/"})
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.status == 307
    await client.aclose()


async def test_plain_calls_may_still_follow_redirects(onchain) -> None:
    plain = make(onchain, private_mode=False)
    response = await plain.get("/v1/directory", follow_redirects=True)
    assert response.status_code == 200
    await plain.aclose()


async def test_head_options_and_pin_without_private_mode(onchain) -> None:
    client = make(onchain)
    for method in ("HEAD", "OPTIONS"):
        with pytest.raises(ConfigurationError):
            await client.request(method, f"/p/{SLUG}")
    plain = make(onchain, private_mode=False)
    with pytest.raises(ConfigurationError):
        await plain.get(f"/p/{SLUG}", private_pin=onchain.key.kid)
    assert onchain.p_requests == []
    await client.aclose()
    await plain.aclose()


# ------------------------------------------------------------------ fail closed on the response


async def test_plaintext_200_from_a_misconfigured_seller_is_never_data(onchain) -> None:
    def plaintext(request: httpx.Request, forwarded: httpx.Response) -> httpx.Response:
        return httpx.Response(200, json={"secret": "leaked"})

    onchain.response_hook = plaintext
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.status == 200 and info.value.code is None and "leaked" not in str(info.value)
    await client.aclose()


async def test_gateway_502_plaintext_carries_status_and_code(onchain) -> None:
    onchain.inner.paid_handler = lambda request, parsed: httpx.Response(  # type: ignore[attr-defined]
        502, json={"error": "upstream_error", "message": "boom"}
    )
    client = make(onchain, max_redeliveries=0)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert (info.value.status, info.value.code) == (502, "upstream_error")
    await client.aclose()


async def test_private_not_enabled_is_raised(onchain) -> None:
    onchain.enabled = False
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert (info.value.status, info.value.code) == (400, "private_not_enabled")
    await client.aclose()


async def test_missing_request_target_plaintext_400_from_seller(onchain) -> None:
    onchain.add_target = False
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert (info.value.status, info.value.code) == (400, "private_request_target_missing")
    await client.aclose()


async def test_wrong_kid_at_the_gateway_is_private_envelope_invalid(onchain) -> None:
    client = make(onchain)
    client._private_keys[("http://gateway.test", SLUG)] = sdk.Private402Info.model_validate(_other_copy())
    onchain.challenge_copy = onchain.body_copy = None
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert (info.value.status, info.value.code) == (400, "private_envelope_invalid")
    assert client._private_keys == {}
    await client.aclose()


@pytest.mark.parametrize("value", [["true"], ["1", "1"], ["0"], []])
async def test_encrypted_header_must_be_exactly_1(onchain, value) -> None:
    def rewrite(request: httpx.Request, forwarded: httpx.Response) -> httpx.Response:
        headers = [(k, v) for k, v in forwarded.headers.multi_items() if k.lower() != "x-kasgate-encrypted"]
        headers += [("X-KasGate-Encrypted", v) for v in value]
        return httpx.Response(forwarded.status_code, headers=headers, content=forwarded.content)

    onchain.response_hook = rewrite
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid):
        await client.post(URL, content=SECRET)
    await client.aclose()


async def test_tampered_response_envelope_fails(onchain) -> None:
    def tamper(request: httpx.Request, forwarded: httpx.Response) -> httpx.Response:
        env = json.loads(forwarded.content)
        ct = bytearray(base64.urlsafe_b64decode(env["ct"] + "=" * (-len(env["ct"]) % 4)))
        ct[0] ^= 1
        env["ct"] = base64.urlsafe_b64encode(bytes(ct)).rstrip(b"=").decode()
        return httpx.Response(forwarded.status_code, headers=forwarded.headers, content=json.dumps(env).encode())

    onchain.response_hook = tamper
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.status == 200 and info.value.code is None
    await client.aclose()


async def test_status_rewrite_by_the_gateway_fails(onchain) -> None:
    onchain.response_hook = lambda request, forwarded: httpx.Response(
        201, headers=forwarded.headers, content=forwarded.content
    )
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid):
        await client.post(URL, content=SECRET)
    await client.aclose()


async def test_replayed_response_for_a_new_request_fails(onchain) -> None:
    client = make(onchain)
    first = await client.post(URL, content=SECRET)
    old = private_call_of(first)
    assert old is not None

    onchain.response_hook = lambda request, forwarded: httpx.Response(
        200, headers=forwarded.headers, content=old.response_envelope
    )
    with pytest.raises(PrivateResponseInvalid):
        await client.post(URL, content=SECRET)
    await client.aclose()


async def test_payment_errors_still_raise_as_payment_errors(onchain) -> None:
    onchain.inner.paid_handler = lambda request, parsed: httpx.Response(  # type: ignore[attr-defined]
        503, json={"error": "tx_rejected", "message": "no"}
    )
    client = make(onchain)
    with pytest.raises(PaymentRejectedError):
        await client.post(URL, content=SECRET)
    await client.aclose()


# ------------------------------------------------------------------ prepaid and trial paths


async def test_prepaid_private_call_binds_the_envelope_and_decrypts() -> None:
    inner = PrepaidGateway()
    inner.balance = 10_000
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper, verify_receipt=True, receipt_signing_pubkey=wrapper.receipt_pubkey)
    response = await client.prepaid_request("POST", URL, content=SECRET)
    assert response.status_code == 200 and response.json()["body"] == SECRET
    challenge = json.loads([r for r in inner.requests if r.url.path == "/v1/prepaid/challenge"][0].content)
    sent = wrapper.p_requests[0].content
    assert challenge["body_hash"] == sdk.prepaid_body_hash(sent)  # the debit is signed over the envelope bytes
    assert len(wrapper.p_requests) == 1
    never_plaintext(wrapper)
    assert sdk.prepaid_receipt_of(response) is not None
    await client.aclose()
    await wrapper.aclose()


async def test_trial_private_call_is_encrypted() -> None:
    inner = TrialGateway()
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper)
    response = await client.post(URL, content=SECRET)
    assert response.status_code == 200 and response.json()["body"] == SECRET
    assert sdk.trial_receipt_of(response) is not None and inner.signatures == []
    trial_challenge = json.loads(inner.trial_requests[0].content)
    trial_call = [r for r in wrapper.p_requests if "X-KasGate-Trial" in r.headers][0]
    assert trial_challenge["body_hash"] == sdk.prepaid_body_hash(trial_call.content)
    never_plaintext(wrapper)

    strict = await client.trial_request("POST", URL, content=SECRET)
    assert strict.json()["body"] == SECRET
    await client.aclose()
    await wrapper.aclose()


async def test_sync_client_private_mode(onchain) -> None:
    import asyncio

    def run() -> httpx.Response:
        client = sdk.KasGateSyncClient(
            PAYER_KEY,
            utxo_provider=static_utxos([make_utxo(0, 500 * 100_000_000)]),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(onchain), base_url="http://gateway.test"),
            private_mode=True,
        )
        try:
            return client.post(URL, content=SECRET)
        finally:
            client.close()

    response = await asyncio.to_thread(run)
    assert response.json()["body"] == SECRET


HANDLER_402_BODY = b'{"error":"payment_expired","message":"handler body"}'


async def test_handler_402_payment_expired_body_pays_once_and_arrives_as_200_with_upstream_status(onchain) -> None:
    client = make(onchain)
    response = await client.get(f"/p/{SLUG}/handler402")

    # the handler's 402 never looks like a payment challenge: exactly one payment built and sent
    assert len(onchain.inner.signatures) == 1
    assert [r.headers.get("PAYMENT-SIGNATURE") is not None for r in onchain.p_requests] == [False, True]
    assert response.status_code == 200 and response.content == HANDLER_402_BODY
    assert response.headers["content-type"] == "application/json" and "x-internal" not in response.headers
    info = private_call_of(response)
    assert info is not None and info.upstream_status == 402 and info.status == 200
    assert receipt_of(response) is not None
    never_plaintext(onchain)
    await client.aclose()


def _settled_402(gateway: FakeGateway, body: dict[str, Any]) -> None:
    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        receipt = sdk.PaymentResponse(
            txId=parsed["signature"].txId, network="kaspa:testnet-10", usdValueAtSettlement="1.00000000"
        ).to_header()
        return httpx.Response(402, headers={"PAYMENT-RESPONSE": receipt}, json=body)

    gateway.paid_handler = handler


@pytest.mark.parametrize("code", ["payment_expired", "tx_rejected", "something_else"])
async def test_settled_402_with_a_receipt_is_never_re_challenged(code: str) -> None:
    inner = FakeGateway()
    _settled_402(inner, {"error": code, "message": "m"})
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper)
    with pytest.raises(PaymentRejectedError) as info:
        await client.post(URL, content=SECRET)
    assert info.value.status_code == 402 and info.value.code == code
    assert len(inner.signatures) == 1  # no second payment built or sent
    assert len([r for r in wrapper.p_requests if "PAYMENT-SIGNATURE" in r.headers]) == 1
    await client.aclose()
    await wrapper.aclose()


async def test_gateway_payment_expired_without_receipt_keeps_the_single_re_challenge(onchain) -> None:
    inner = onchain.inner
    calls = {"n": 0}

    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(402, json={"error": "payment_expired", "message": "nonce expired"})
        receipt = sdk.PaymentResponse(
            txId=parsed["signature"].txId, network="kaspa:testnet-10", usdValueAtSettlement="1.00000000"
        ).to_header()
        return httpx.Response(200, headers={"PAYMENT-RESPONSE": receipt}, json={"ok": True})

    inner.paid_handler = handler
    client = make(onchain)
    response = await client.post(URL, content=SECRET)
    assert response.json()["body"] == SECRET
    assert len(inner.signatures) == 2
    await client.aclose()


# ------------------------------------------------------------------ settled 402 (X-KasGate-Receipt), prepaid 402, upstream-status rule


@pytest.mark.parametrize("header", ["X-KasGate-Receipt", "PAYMENT-RESPONSE"])
async def test_settled_402_carrying_either_gateway_receipt_header_is_never_re_challenged(header: str) -> None:
    inner = FakeGateway()

    def handler(request: httpx.Request, parsed: dict[str, Any]) -> httpx.Response:
        value = (
            "opaque-receipt"
            if header == "X-KasGate-Receipt"
            else sdk.PaymentResponse(
                txId=parsed["signature"].txId, network="kaspa:testnet-10", usdValueAtSettlement="1.00000000"
            ).to_header()
        )
        return httpx.Response(402, headers={header: value}, json={"error": "payment_expired", "message": "m"})

    inner.paid_handler = handler
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper)
    with pytest.raises(PaymentRejectedError) as info:
        await client.post(URL, content=SECRET)
    assert info.value.status_code == 402 and info.value.settled is True
    assert len(inner.signatures) == 1  # one payment built, one paid send, no re-challenge
    assert len([r for r in wrapper.p_requests if "PAYMENT-SIGNATURE" in r.headers]) == 1
    await client.aclose()
    await wrapper.aclose()


async def test_rejected_error_settled_flag_tracks_the_receipt_headers() -> None:
    def rejected(headers: dict[str, str] | None) -> PaymentRejectedError:
        response = None if headers is None else httpx.Response(402, headers=headers)
        return PaymentRejectedError(402, "x", "m", response)

    assert rejected(None).settled is False
    assert rejected({}).settled is False
    for name in ("PAYMENT-RESPONSE", "X-KasGate-Receipt", "x-kasgate-prepaid-receipt"):
        assert rejected({name: "v"}).settled is True
    assert sdk.carries_settlement_receipt(None) is False
    assert sdk.PaymentReceiptError("m", httpx.Response(200, headers={"X-KasGate-Receipt": "v"})).settled is True


async def test_gateway_payment_expired_without_any_receipt_is_not_settled() -> None:
    inner = FakeGateway()
    inner.paid_handler = lambda request, parsed: httpx.Response(402, json={"error": "payment_expired", "message": "m"})
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper)
    with pytest.raises(sdk.PaymentExpiredError) as info:
        await client.post(URL, content=SECRET)
    assert info.value.settled is False
    assert len(inner.signatures) == 2  # exactly the one re-challenge
    await client.aclose()
    await wrapper.aclose()


async def test_prepaid_private_402_with_a_debit_receipt_raises_instead_of_returning_data() -> None:
    inner = PrepaidGateway()
    inner.balance = 10_000
    inner.call_status = 402
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper)
    with pytest.raises(PaymentRejectedError) as info:
        await client.prepaid_request("POST", URL, content=SECRET)
    assert info.value.status_code == 402 and info.value.settled is True
    assert len([r for r in wrapper.p_requests]) == 1  # prepaid never retries
    await client.aclose()
    await wrapper.aclose()


async def test_prepaid_plain_402_with_a_receipt_is_unchanged_outside_private_mode() -> None:
    inner = PrepaidGateway()
    inner.balance = 10_000
    inner.call_status = 402
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper, private_mode=False)
    response = await client.prepaid_request("POST", URL, content=SECRET)
    assert response.status_code == 402 and sdk.prepaid_receipt_of(response) is not None
    await client.aclose()
    await wrapper.aclose()


def _forge_response(wrapper: PrivateGatewayWrapper, status: int, inner_json: bytes) -> None:
    """Make the gateway return a validly encrypted response whose inner message is exactly inner_json."""

    class Forged(InnerMessage):
        def to_bytes(self, *, response: bool) -> bytes:
            return inner_json

    def hook(request: httpx.Request, forwarded: httpx.Response) -> httpx.Response:
        opened = open_request(wrapper.key.private_key, request.method, normalized_target(request), request.content)
        envelope = seal_response(wrapper.key.private_key, opened.reply, status, Forged(body=b""))
        headers = {"content-type": "application/kasgate-encrypted+json", "x-kasgate-encrypted": "1"}
        return httpx.Response(status, headers=headers, content=envelope)

    wrapper.response_hook = hook


def _inner(upstream_status: str | None, body: bytes) -> bytes:
    h = {} if upstream_status is None else {"upstream-status": upstream_status}
    return json.dumps({"h": h, "b": base64.urlsafe_b64encode(body).rstrip(b"=").decode()}, separators=(",", ":")).encode()


@pytest.mark.parametrize(
    ("status", "upstream", "body"),
    [
        (200, "204", b"x"),  # a body with a non-402 upstream-status
        (200, "200", b"x"),
        (200, "500", b"x"),
        (201, "204", b""),  # upstream-status off outer 200
        (500, "402", b'{"error":"x"}'),
        (400, "204", b""),
        (200, "99", b""),  # not a status from 100 to 599
        (200, "600", b""),
        (200, "0204", b""),
        (200, "20", b""),
        (200, " 204", b""),
        (200, "204 ", b""),
        (200, "+204", b""),
        (200, "２０４", b""),  # full-width digits
        (200, "", b""),
    ],
)
async def test_bad_upstream_status_combinations_are_private_response_invalid(
    onchain, status: int, upstream: str, body: bytes
) -> None:
    _forge_response(onchain, status, _inner(upstream, body))
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.status == status
    await client.aclose()


@pytest.mark.parametrize(
    ("upstream", "body"),
    [("204", b""), ("205", b""), ("304", b""), ("100", b""), ("599", b""), ("402", b""), ("402", b'{"error":"h"}')],
)
async def test_valid_upstream_status_combinations_are_accepted(onchain, upstream: str, body: bytes) -> None:
    _forge_response(onchain, 200, _inner(upstream, body))
    client = make(onchain)
    response = await client.post(URL, content=SECRET)
    info = private_call_of(response)
    assert response.status_code == 200 and response.content == body
    assert info is not None and info.upstream_status == int(upstream)
    await client.aclose()


async def test_response_without_upstream_status_may_carry_a_body_on_any_status(onchain) -> None:
    _forge_response(onchain, 200, _inner(None, b"plain body"))
    client = make(onchain)
    response = await client.post(URL, content=SECRET)
    assert response.content == b"plain body"
    info = private_call_of(response)
    assert info is not None and info.upstream_status is None
    await client.aclose()


async def test_private_response_invalid_after_a_paid_send_carries_the_settled_flag(onchain) -> None:
    onchain.response_hook = lambda request, forwarded: httpx.Response(200, json={"secret": "leaked"})
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.settled is True  # the paid response carried X-KasGate-Receipt
    assert not hasattr(info.value, "response") and "leaked" not in str(info.value)
    await client.aclose()

    def tamper(request: httpx.Request, forwarded: httpx.Response) -> httpx.Response:
        env = json.loads(forwarded.content)
        env["n"] = env["n"][:-2] + ("AA" if not env["n"].endswith("AA") else "BB")
        return httpx.Response(forwarded.status_code, headers=forwarded.headers, content=json.dumps(env).encode())

    onchain.response_hook = tamper
    client = make(onchain)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.settled is True
    await client.aclose()


async def test_private_response_invalid_without_a_receipt_is_not_settled(onchain) -> None:
    onchain.inner.paid_handler = lambda request, parsed: httpx.Response(  # type: ignore[attr-defined]
        502, json={"error": "upstream_error", "message": "boom"}
    )
    client = make(onchain, max_redeliveries=0)
    with pytest.raises(PrivateResponseInvalid) as info:
        await client.post(URL, content=SECRET)
    assert info.value.settled is False  # no receipt header...
    assert sdk.settlement_of(info.value) is None  # ...but the signed tx was quarantined: budget callers still commit
    await client.aclose()
    assert PrivateResponseInvalid(200, None, "r").settled is False
    assert sdk.settlement_of(PrivateResponseInvalid(200, None, "r")) is False
    assert PrivateResponseInvalid(200, None, "r", settled=True).settled is True


async def test_prepaid_private_handler_402_is_an_encrypted_200_and_never_a_payment_error() -> None:
    inner = PrepaidGateway()
    inner.balance = 10_000
    wrapper = PrivateGatewayWrapper(inner)
    client = make(wrapper)
    response = await client.prepaid_request("POST", f"/p/{SLUG}/handler402", content=SECRET)
    assert response.status_code == 200 and response.content == HANDLER_402_BODY
    info = private_call_of(response)
    assert info is not None and info.upstream_status == 402 and info.status == 200
    assert sdk.prepaid_receipt_of(response) is not None
    assert len(wrapper.p_requests) == 1  # prepaid never retries: one debit, one call
    assert len([r for r in inner.requests if r.url.path == "/v1/prepaid/challenge"]) == 1
    never_plaintext(wrapper)
    await client.aclose()
    await wrapper.aclose()
