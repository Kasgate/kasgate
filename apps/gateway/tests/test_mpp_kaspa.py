"""GateKeeper MPP (method="kaspa") rail tests (IETF draft-httpauth-payment-01)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from kaspa import Address, PaymentOutput, Transaction, create_transactions, sign_message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bip340 import verify_schnorr
from app.kaspa_engine import KaspaEngine, PaymentVerificationError, VerifiedPayment
from app.models import Endpoint, Settlement
from app.mpp import (
    HEADER_AUTHORIZATION,
    HEADER_PAYMENT_RECEIPT,
    HEADER_WWW_AUTHENTICATE,
    MPP_MAX_HEADER_BYTES,
    b64url_decode_strict,
    b64url_encode,
    canonical_json_bytes,
    compute_body_digest,
    format_www_authenticate_header,
    mpp_challenge_key,
    sanitize_auth_param,
)
from app.receipts import receipt_digest
from app.schemas import (
    HEADER_CHANNEL_VOUCHER,
    HEADER_K402_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    HEADER_PREPAID_RECEIPT,
    HEADER_TRIAL_CALL,
    HEADER_TRIAL_OFFER,
    K402UtxoOffer,
    PrepaidChallenge,
    PrepaidDepositQuote,
    prepaid_body_hash,
)
from tests.conftest import (
    PAYER_ADDRESS,
    PAYER_KEY,
    PRICE_SOMPI,
    Seed,
    SettingsOverride,
    StubEngine,
    Upstream,
    make_signature_header,
    paid_headers,
    payer_proof,
    seed_endpoint,
)
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX, TEST_RECEIPT_SECRET_HEX
from tests.test_k402 import FakeNode, build_tx, hotwallet_outputs, make_engine, payer_entries

_AUTH_PARAM_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


@pytest.fixture(autouse=True)
def _stub_k402(stub_engine: StubEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    async def verify_k402(
        tx_id: str, offer: K402UtxoOffer, *, required_payload: bytes | None = None
    ) -> VerifiedPayment:
        err = getattr(stub_engine, "k402_error", None)
        if err is not None:
            raise err
        return VerifiedPayment(
            tx_id=tx_id,
            payer_address=None,
            total_sompi=offer.total_sompi,
            merchant_sompi=offer.merchant_sompi,
            fee_sompi=offer.fee_sompi,
        )

    monkeypatch.setattr(stub_engine, "verify_k402", verify_k402, raising=False)


def _parse_www_authenticate_headers(response: httpx.Response) -> dict[str, dict[str, str]]:
    """Parse all WWW-Authenticate: Payment headers keyed by intent."""
    parsed: dict[str, dict[str, str]] = {}
    for raw in response.headers.get_list(HEADER_WWW_AUTHENTICATE):
        assert raw.startswith("Payment "), raw
        params = dict(_AUTH_PARAM_RE.findall(raw[len("Payment ") :]))
        assert "intent" in params, raw
        parsed[params["intent"]] = params
    return parsed


def _encode_credential(challenge: dict[str, Any], payload: dict[str, Any], *, scheme: str = "Payment") -> str:
    cred = {"challenge": challenge, "payload": payload}
    return f"{scheme} {b64url_encode(canonical_json_bytes(cred))}"


def _decode_b64url_json(value: str) -> dict[str, Any]:
    data = json.loads(b64url_decode_strict(value).decode("utf-8"))
    assert isinstance(data, dict)
    return data


def _verify_bip340_receipt(receipt: dict[str, Any], body: bytes, pubkey: str = TEST_RECEIPT_PUBKEY_HEX) -> bool:
    fields = {k: v for k, v in receipt.items() if k != "gateway_signature"}
    if receipt.get("scheme") != "kasgate-receipt-v1":
        return False
    if hashlib.sha256(body).hexdigest() != fields.get("response_sha256"):
        return False
    return verify_schnorr(receipt_digest(fields), bytes.fromhex(pubkey), bytes.fromhex(receipt["gateway_signature"]))


async def _fund_prepaid(client: httpx.AsyncClient, slug: str = "weather", amount: int = 3_000_000_000) -> None:
    quote_resp = await client.post(
        "/v1/prepaid/deposits/quote",
        json={"slug": slug, "payer_address": PAYER_ADDRESS, "amount_sompi": amount},
    )
    assert quote_resp.status_code == 201, quote_resp.text
    quote = PrepaidDepositQuote.model_validate(quote_resp.json())
    dep_header = make_signature_header(None, quote.required.nonce, payer_key=PAYER_KEY)
    dep_resp = await client.post("/v1/prepaid/deposits", headers={HEADER_PAYMENT_SIGNATURE: dep_header})
    assert dep_resp.status_code == 201, dep_resp.text


async def _prepaid_debit_challenge(
    client: httpx.AsyncClient, *, slug: str = "weather", method: str = "GET", body: bytes = b""
) -> PrepaidChallenge:
    resp = await client.post(
        "/v1/prepaid/challenge",
        json={
            "slug": slug,
            "payer_address": PAYER_ADDRESS,
            "method": method,
            "path": f"/p/{slug}",
            "body_hash": prepaid_body_hash(body),
        },
    )
    assert resp.status_code == 201, resp.text
    return PrepaidChallenge.model_validate(resp.json())


# ---------------------------------------------------------------- 402 Challenge tests


async def test_402_emits_additive_www_authenticate_charge_and_session(
    client: httpx.AsyncClient,
    seeded: Seed,
) -> None:
    resp = await client.get("/p/weather")
    assert resp.status_code == 402
    assert HEADER_PAYMENT_REQUIRED in resp.headers
    assert HEADER_PAYMENT_RECEIPT not in resp.headers

    body = resp.json()
    assert isinstance(body.get("accepts"), list) and len(body["accepts"]) >= 2

    challenges = _parse_www_authenticate_headers(resp)
    assert "charge" in challenges
    assert "session" in challenges

    charge = challenges["charge"]
    assert charge["method"] == "kaspa"
    assert charge["intent"] == "charge"
    assert charge["id"].startswith("mpp_")
    assert charge["expires"].endswith("Z")
    assert "digest" not in charge

    charge_req = _decode_b64url_json(charge["request"])
    assert charge_req["currency"] == "KAS"
    assert int(charge_req["amount"]) == PRICE_SOMPI
    details = charge_req["methodDetails"]
    assert details["network"] == "kaspa:testnet-10"
    assert details["paymentId"] == details["memo"]
    assert int(details["merchantAmountSompi"]) + int(details["feeAmountSompi"]) == PRICE_SOMPI
    assert details["feeAddress"]

    session_ch = challenges["session"]
    assert session_ch["method"] == "kaspa"
    assert session_ch["intent"] == "session"
    assert session_ch["id"] != charge["id"]
    session_req = _decode_b64url_json(session_ch["request"])
    assert session_req["methodDetails"]["sessionType"] == "kasgate-prepaid"
    assert session_req["methodDetails"]["depositUrl"].endswith("/v1/prepaid/deposits")
    assert session_req["methodDetails"]["nonce"]


async def test_post_402_emits_rfc9530_body_digest_and_enforces_it(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    post_body = b'{"city":"hanoi"}'
    expected_digest = compute_body_digest(post_body)
    assert expected_digest == f"sha-256=:{base64.b64encode(hashlib.sha256(post_body).digest()).decode('ascii')}:"

    resp402 = await client.post("/p/weather", content=post_body)
    assert resp402.status_code == 402
    challenges = _parse_www_authenticate_headers(resp402)
    charge = challenges["charge"]
    assert charge["digest"] == expected_digest

    txid = "11" * 32
    # Retry with a DIFFERENT body must be rejected (digest mismatch)
    bad_retry = await client.post(
        "/p/weather",
        content=b'{"city":"saigon"}',
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": txid})},
    )
    assert bad_retry.status_code == 402
    assert HEADER_PAYMENT_RECEIPT not in bad_retry.headers
    assert HEADER_WWW_AUTHENTICATE in bad_retry.headers

    # Retry with the EXACT body succeeds
    ok_retry = await client.post(
        "/p/weather",
        content=post_body,
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": txid})},
    )
    assert ok_retry.status_code == 200, ok_retry.text
    assert HEADER_PAYMENT_RECEIPT in ok_retry.headers


# ---------------------------------------------------------------- Charge: txid & rawTx


async def test_mpp_charge_txid_succeeds_with_bip340_payment_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    resp402 = await client.get("/p/weather")
    assert resp402.status_code == 402
    charge = _parse_www_authenticate_headers(resp402)["charge"]

    txid = "22" * 32
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": txid})},
    )
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RESPONSE in resp.headers
    assert HEADER_PAYMENT_RECEIPT in resp.headers

    pr = _decode_b64url_json(resp.headers[HEADER_PAYMENT_RECEIPT])
    assert pr["status"] == "success"
    assert pr["method"] == "kaspa"
    assert pr["intent"] == "charge"
    assert pr["challengeId"] == charge["id"]
    assert pr["reference"] == txid
    assert pr["network"] == "kaspa:testnet-10"
    assert pr["keysUrl"].endswith("/.well-known/kasgate-keys.json")
    assert pr["timestamp"].endswith("Z")
    assert isinstance(pr["receipt"], dict)
    assert _verify_bip340_receipt(pr["receipt"], resp.content)

    # Authorization: Payment must be stripped before reaching upstream
    assert all(
        not v.lower().startswith("payment ")
        for k, v in upstream.requests[-1].headers.items()
        if k.lower() == "authorization"
    )


async def test_mpp_charge_rawtx_succeeds_with_payment_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    resp402 = await client.get("/p/weather")
    assert resp402.status_code == 402
    charge = _parse_www_authenticate_headers(resp402)["charge"]
    charge_req = _decode_b64url_json(charge["request"])
    nonce = charge_req["methodDetails"]["paymentId"]

    txid = "33" * 32
    proof = payer_proof(nonce, txid, PAYER_KEY)
    raw_tx = json.dumps({"id": txid})
    resp = await client.get(
        "/p/weather",
        headers={
            HEADER_AUTHORIZATION: _encode_credential(
                charge,
                {
                    "type": "rawTx",
                    "rawTx": raw_tx,
                    "payerAddress": PAYER_ADDRESS,
                    "payerSignature": proof,
                },
            )
        },
    )
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RESPONSE in resp.headers
    assert HEADER_PAYMENT_RECEIPT in resp.headers
    pr = _decode_b64url_json(resp.headers[HEADER_PAYMENT_RECEIPT])
    assert pr["status"] == "success"
    assert pr["intent"] == "charge"
    assert pr["reference"] == txid
    assert pr["challengeId"] == charge["id"]


# ---------------------------------------------------------------- Session: prepaid


async def test_mpp_session_prepaid_succeeds_with_payment_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    await _fund_prepaid(client, slug="weather")

    resp402 = await client.get("/p/weather")
    assert resp402.status_code == 402
    session_ch = _parse_www_authenticate_headers(resp402)["session"]

    debit_ch = await _prepaid_debit_challenge(client, slug="weather")
    sig = sign_message(debit_ch.message, PAYER_KEY)

    resp = await client.get(
        "/p/weather",
        headers={
            HEADER_AUTHORIZATION: _encode_credential(
                session_ch,
                {"type": "prepaid", "nonce": debit_ch.nonce, "signature": sig},
            )
        },
    )
    assert resp.status_code == 200, resp.text
    assert HEADER_PREPAID_RECEIPT in resp.headers
    assert HEADER_PAYMENT_RECEIPT in resp.headers

    pr = _decode_b64url_json(resp.headers[HEADER_PAYMENT_RECEIPT])
    assert pr["status"] == "success"
    assert pr["method"] == "kaspa"
    assert pr["intent"] == "session"
    assert pr["challengeId"] == session_ch["id"]
    assert pr["reference"]
    assert isinstance(pr["receipt"], dict)
    assert _verify_bip340_receipt(pr["receipt"], resp.content)


# ---------------------------------------------------------------- Case-insensitive scheme & Bearer passthrough


@pytest.mark.parametrize("scheme", ["payment", "PAYMENT", "PaYmEnT"])
async def test_mpp_scheme_is_case_insensitive(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    scheme: str,
) -> None:
    resp402 = await client.get("/p/weather")
    charge = _parse_www_authenticate_headers(resp402)["charge"]
    txid = hashlib.sha256(f"case-{scheme}".encode()).hexdigest()
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": txid}, scheme=scheme)},
    )
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RECEIPT in resp.headers


async def test_authorization_bearer_passes_through_untouched(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    # Unpaid request with Bearer gets normal 402 (not treated as MPP credential)
    unpaid = await client.get("/p/weather", headers={HEADER_AUTHORIZATION: "Bearer upstream-secret-token"})
    assert unpaid.status_code == 402
    assert HEADER_PAYMENT_REQUIRED in unpaid.headers
    assert HEADER_WWW_AUTHENTICATE in unpaid.headers

    # Paid request with PAYMENT-SIGNATURE forwards Bearer to upstream untouched
    headers = await paid_headers(client, "44" * 32)
    headers[HEADER_AUTHORIZATION] = "Bearer upstream-secret-token"
    paid = await client.get("/p/weather", headers=headers)
    assert paid.status_code == 200, paid.text
    assert HEADER_PAYMENT_RECEIPT not in paid.headers
    assert any(
        k.lower() == "authorization" and v == "Bearer upstream-secret-token"
        for k, v in upstream.requests[-1].headers.items()
    )


# ---------------------------------------------------------------- Replay, tampering, expiry, wrong endpoint


async def test_mpp_replay_rejected_without_payment_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    resp402 = await client.get("/p/weather")
    charge = _parse_www_authenticate_headers(resp402)["charge"]
    txid = "55" * 32
    auth = _encode_credential(charge, {"type": "txid", "txid": txid})

    first = await client.get("/p/weather", headers={HEADER_AUTHORIZATION: auth})
    assert first.status_code == 200
    assert HEADER_PAYMENT_RECEIPT in first.headers

    # Reusing the same challenge + txid fails (consumed challenge -> 402 with fresh WWW-Authenticate)
    replay_same_challenge = await client.get("/p/weather", headers={HEADER_AUTHORIZATION: auth})
    assert replay_same_challenge.status_code in (402, 409)
    assert HEADER_PAYMENT_RECEIPT not in replay_same_challenge.headers
    assert HEADER_WWW_AUTHENTICATE in replay_same_challenge.headers

    # Reusing the same txid on a FRESH challenge hits 409 payment_replayed and still gets fresh WWW-Authenticate
    fresh402 = await client.get("/p/weather")
    fresh_charge = _parse_www_authenticate_headers(fresh402)["charge"]
    replay_tx = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(fresh_charge, {"type": "txid", "txid": txid})},
    )
    assert replay_tx.status_code == 409
    assert HEADER_PAYMENT_RECEIPT not in replay_tx.headers
    assert HEADER_WWW_AUTHENTICATE in replay_tx.headers


@pytest.mark.parametrize("tamper_field", ["request", "expires", "realm", "id", "method", "intent", "digest"])
async def test_mpp_tampered_challenge_fields_rejected(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    tamper_field: str,
) -> None:
    resp402 = await client.get("/p/weather")
    charge = dict(_parse_www_authenticate_headers(resp402)["charge"])

    if tamper_field == "request":
        req_obj = _decode_b64url_json(charge["request"])
        req_obj["amount"] = "1"
        charge["request"] = b64url_encode(canonical_json_bytes(req_obj))
    elif tamper_field == "expires":
        charge["expires"] = "2099-01-01T00:00:00Z"
    elif tamper_field == "realm":
        charge["realm"] = "evil.example.com"
    elif tamper_field == "id":
        charge["id"] = "mpp_" + "0" * 32
    elif tamper_field == "method":
        charge["method"] = "ethereum"
    elif tamper_field == "intent":
        charge["intent"] = "session"
    elif tamper_field == "digest":
        charge["digest"] = compute_body_digest(b"unexpected") or ""

    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": "66" * 32})},
    )
    assert resp.status_code == 402
    assert HEADER_PAYMENT_RECEIPT not in resp.headers
    assert HEADER_WWW_AUTHENTICATE in resp.headers


async def test_mpp_wrong_endpoint_and_expired_challenge_rejected(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    async with sessionmaker() as db:
        db.add(
            Endpoint(
                merchant_id=seeded.merchant_id,
                slug="other-api",
                name="Other API",
                upstream_url="https://api.upstream.test/other",
                price_sompi=PRICE_SOMPI,
                allowed_methods=["GET", "POST"],
                is_active=True,
            )
        )
        await db.commit()

    resp402 = await client.get("/p/weather")
    charge = _parse_www_authenticate_headers(resp402)["charge"]
    auth = _encode_credential(charge, {"type": "txid", "txid": "77" * 32})

    # Submitting /p/weather's challenge to /p/other-api fails
    wrong_ep = await client.get("/p/other-api", headers={HEADER_AUTHORIZATION: auth})
    assert wrong_ep.status_code == 402
    assert HEADER_PAYMENT_RECEIPT not in wrong_ep.headers
    assert HEADER_WWW_AUTHENTICATE in wrong_ep.headers

    # Force-expire the stored challenge timestamp in Redis
    key = mpp_challenge_key(charge["id"])
    raw = json.loads(await redis.get(key))
    raw["expires_at_ts"] = int((datetime.now(UTC) - timedelta(seconds=10)).timestamp())
    await redis.set(key, json.dumps(raw), ex=60)

    expired = await client.get("/p/weather", headers={HEADER_AUTHORIZATION: auth})
    assert expired.status_code == 402
    assert HEADER_PAYMENT_RECEIPT not in expired.headers
    assert HEADER_WWW_AUTHENTICATE in expired.headers


# ---------------------------------------------------------------- Single-rail 400, oversized 400, sanitization, CORS


@pytest.mark.parametrize(
    "other_header",
    [
        HEADER_PAYMENT_SIGNATURE,
        HEADER_K402_PAYMENT,
        HEADER_PREPAID_DEBIT,
        HEADER_TRIAL_CALL,
        HEADER_CHANNEL_VOUCHER,
    ],
)
async def test_dual_payment_header_returns_400(
    client: httpx.AsyncClient,
    seeded: Seed,
    other_header: str,
) -> None:
    resp402 = await client.get("/p/weather")
    charge = _parse_www_authenticate_headers(resp402)["charge"]
    auth = _encode_credential(charge, {"type": "txid", "txid": "88" * 32})
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: auth, other_header: "dummy"},
    )
    assert resp.status_code == 400
    assert HEADER_PAYMENT_RECEIPT not in resp.headers


async def test_oversized_authorization_header_returns_400(
    client: httpx.AsyncClient,
    seeded: Seed,
) -> None:
    oversized = "Payment " + ("A" * (MPP_MAX_HEADER_BYTES + 16))
    resp = await client.get("/p/weather", headers={HEADER_AUTHORIZATION: oversized})
    assert resp.status_code == 400
    assert HEADER_PAYMENT_RECEIPT not in resp.headers


def test_header_injection_sanitization() -> None:
    dirty = 'evil\r\nInjected: yes"\\\x00\x1f\x7f'
    cleaned = sanitize_auth_param(dirty)
    assert "\r" not in cleaned
    assert "\n" not in cleaned
    assert '"' not in cleaned
    assert "\\" not in cleaned
    assert cleaned == "evilInjected: yes"

    hdr = format_www_authenticate_header(
        challenge_id='mpp_1"\r\nX-Bad: 1',
        realm="gw.example.com\nEvil: 2",
        intent="charge",
        expires="2026-12-23T12:00:00Z",
        request_b64="abc",
    )
    assert "\r" not in hdr and "\n" not in hdr


async def test_cors_exposes_www_authenticate_and_payment_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
) -> None:
    resp = await client.get("/p/weather", headers={"Origin": "http://localhost:3000"})
    assert resp.status_code == 402
    exposed = resp.headers.get("access-control-expose-headers", "")
    assert HEADER_WWW_AUTHENTICATE in exposed
    assert HEADER_PAYMENT_RECEIPT in exposed


async def test_no_payment_receipt_on_verification_or_upstream_error(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    resp402 = await client.get("/p/weather")
    charge = _parse_www_authenticate_headers(resp402)["charge"]

    # Verification error (underpaid) -> 402 with fresh WWW-Authenticate, NO Payment-Receipt
    stub_engine.k402_error = PaymentVerificationError("underpaid", "merchant output underpaid")
    try:
        err_resp = await client.get(
            "/p/weather",
            headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": "99" * 32})},
        )
    finally:
        stub_engine.k402_error = None
    assert err_resp.status_code == 402
    assert HEADER_PAYMENT_RECEIPT not in err_resp.headers
    assert HEADER_WWW_AUTHENTICATE in err_resp.headers

    # Upstream 500 error -> NO Payment-Receipt
    resp402_b = await client.get("/p/weather")
    charge_b = _parse_www_authenticate_headers(resp402_b)["charge"]
    upstream.handler = lambda req: httpx.Response(500, content=b"boom")
    err_500 = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge_b, {"type": "txid", "txid": "aa" * 32})},
    )
    assert err_500.status_code == 500
    assert HEADER_PAYMENT_RECEIPT not in err_500.headers


# ---------------------------------------------------------------- Round 2 regression tests


async def test_deeply_nested_json_credential_is_400_not_500(
    client: httpx.AsyncClient,
    seeded: Seed,
) -> None:
    nested = ("[" * 15000 + "]" * 15000).encode()
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: "Payment " + b64url_encode(nested)},
    )
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": "invalid_payment_header", "detail": "Invalid payment header."}
    assert HEADER_PAYMENT_RECEIPT not in resp.headers
    assert HEADER_WWW_AUTHENTICATE not in resp.headers


async def test_two_authorization_payment_headers_rejected_400(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    charge = _parse_www_authenticate_headers(await client.get("/p/weather"))["charge"]
    a = _encode_credential(charge, {"type": "txid", "txid": "b1" * 32})
    b = _encode_credential(charge, {"type": "txid", "txid": "b2" * 32})
    resp = await client.get(
        "/p/weather",
        headers=[(HEADER_AUTHORIZATION, a), (HEADER_AUTHORIZATION, "Bearer tok"), (HEADER_AUTHORIZATION, b)],
    )
    assert resp.status_code == 400
    assert HEADER_PAYMENT_RECEIPT not in resp.headers
    assert upstream.requests == []


async def test_bearer_before_payment_plus_payment_signature_rejected_400(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    paid = await paid_headers(client, "c1" * 32)
    charge = _parse_www_authenticate_headers(await client.get("/p/weather"))["charge"]
    mpp = _encode_credential(charge, {"type": "txid", "txid": "c2" * 32})
    resp = await client.get(
        "/p/weather",
        headers=[
            (HEADER_AUTHORIZATION, "Bearer tok"),
            (HEADER_AUTHORIZATION, mpp),
            (HEADER_PAYMENT_SIGNATURE, paid[HEADER_PAYMENT_SIGNATURE]),
        ],
    )
    assert resp.status_code == 400
    assert HEADER_PAYMENT_RECEIPT not in resp.headers
    assert upstream.requests == []


@pytest.mark.parametrize("bearer_first", [True, False])
async def test_bearer_alongside_payment_succeeds_and_only_bearer_is_forwarded(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
    bearer_first: bool,
) -> None:
    charge = _parse_www_authenticate_headers(await client.get("/p/weather"))["charge"]
    mpp = (HEADER_AUTHORIZATION, _encode_credential(charge, {"type": "txid", "txid": "d1" * 32}))
    bearer = (HEADER_AUTHORIZATION, "Bearer upstream-secret-token")
    headers = [bearer, mpp] if bearer_first else [mpp, bearer]
    resp = await client.get("/p/weather", headers=headers)
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RECEIPT in resp.headers
    forwarded = upstream.requests[-1].headers.get_list("authorization")
    assert forwarded == ["Bearer upstream-secret-token"]


async def test_upstream_payment_receipt_is_stripped_on_non_mpp_paid_response(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    upstream.handler = lambda req: httpx.Response(200, json={"ok": True}, headers={HEADER_PAYMENT_RECEIPT: "forged"})
    headers = await paid_headers(client, "e1" * 32)
    resp = await client.get("/p/weather", headers=headers)
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RECEIPT not in resp.headers


async def test_upstream_payment_receipt_cannot_override_gateway_mpp_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    stub_engine: StubEngine,
    upstream: Upstream,
) -> None:
    upstream.handler = lambda req: httpx.Response(200, json={"ok": True}, headers={HEADER_PAYMENT_RECEIPT: "forged"})
    charge = _parse_www_authenticate_headers(await client.get("/p/weather"))["charge"]
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": "e2" * 32})},
    )
    assert resp.status_code == 200, resp.text
    values = resp.headers.get_list(HEADER_PAYMENT_RECEIPT)
    assert len(values) == 1 and values[0] != "forged"
    assert _decode_b64url_json(values[0])["challengeId"] == charge["id"]


async def test_trial_enabled_402_keeps_charge_and_session_www_authenticate(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Advertising the free trial rebuilds the 402 body; both MPP challenges must survive the rebuild."""
    await seed_endpoint(sessionmaker, free_trial_calls=2)
    resp = await client.get("/p/weather")
    assert resp.status_code == 402, resp.text
    assert HEADER_PAYMENT_REQUIRED in resp.headers
    assert HEADER_TRIAL_OFFER in resp.headers
    body = resp.json()
    assert body["trial"]["freeTrialCalls"] == 2
    assert len(resp.headers.get_list("content-type")) == 1
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.headers["content-length"] == str(len(resp.content))

    raw = resp.headers.get_list(HEADER_WWW_AUTHENTICATE)
    assert len(raw) == 2, raw
    challenges = _parse_www_authenticate_headers(resp)
    assert set(challenges) == {"charge", "session"}
    assert challenges["charge"]["method"] == "kaspa"
    assert challenges["session"]["method"] == "kaspa"
    assert challenges["charge"]["id"] != challenges["session"]["id"]
    assert _decode_b64url_json(challenges["session"]["request"])["methodDetails"]["sessionType"] == "kasgate-prepaid"


async def test_trial_enabled_prepaid_only_402_keeps_session_www_authenticate(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await seed_endpoint(sessionmaker, slug="cheapo", price_sompi=1_000, prepaid_only=True, free_trial_calls=1)
    resp = await client.get("/p/cheapo")
    assert resp.status_code == 402, resp.text
    assert HEADER_TRIAL_OFFER in resp.headers
    assert "trial" in resp.json()
    challenges = _parse_www_authenticate_headers(resp)
    assert set(challenges) == {"session"}


# ---------------------------------------------------------------- Unmocked L1 verifier: exact untagged MPP amounts


@pytest.fixture
def l1_node(app: Any) -> Iterator[FakeNode]:
    """Serve the REAL KaspaEngine.verify_k402 output/amount checks from a fake node (no stubbed verifier)."""
    fake = FakeNode()
    app.state.engine = make_engine(fake)
    yield fake


def build_memo_tx(outputs: list[tuple[str, int]], memo: str | None, payload: bytes | None = None) -> Transaction:
    """A payer transaction paying outputs, carrying kasgate:v1:<memo> (or an explicit payload, or none)."""
    data = payload if payload is not None else (None if memo is None else b"kasgate:v1:" + memo.encode("ascii"))
    bundle = create_transactions(
        network_id="testnet-10",
        entries=payer_entries(),
        outputs=[PaymentOutput(Address(address), amount) for address, amount in outputs],
        change_address=PAYER_KEY.to_address("testnet"),
        priority_fee=0,
        payload=data,
    )
    pending = bundle["transactions"][-1]
    pending.sign([PAYER_KEY])
    tx: Transaction = pending.transaction
    return tx


def _quoted_outputs(details: dict[str, Any]) -> list[tuple[str, int]]:
    return [
        (details["merchantAddress"], int(details["merchantAmountSompi"])),
        (details["feeAddress"], int(details["feeAmountSompi"])),
    ]


def _k402_offer_from_402(response: httpx.Response) -> K402UtxoOffer:
    (_, k402, _) = response.json()["accepts"]
    return K402UtxoOffer.model_validate(k402)


async def _charge_402(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, str], dict[str, Any], K402UtxoOffer]:
    # Pin k402's random sompi tag to a nonzero value so the tagged k402 offer always differs from the MPP quote.
    monkeypatch.setattr("app.proxy.new_k402_tag", lambda: 439_518)
    resp402 = await client.get("/p/weather")
    assert resp402.status_code == 402, resp402.text
    charge = _parse_www_authenticate_headers(resp402)["charge"]
    details = _decode_b64url_json(charge["request"])["methodDetails"]
    offer = _k402_offer_from_402(resp402)
    assert offer.merchant_sompi != int(details["merchantAmountSompi"]), "test needs a tagged k402 offer"
    return charge, details, offer


async def test_mpp_txid_settles_exact_quoted_untagged_amounts_with_real_verifier(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    charge, details, offer = await _charge_402(client, monkeypatch)
    merchant, fee = int(details["merchantAmountSompi"]), int(details["feeAmountSompi"])
    tx = build_memo_tx([(details["merchantAddress"], merchant), (details["feeAddress"], fee)], details["memo"])
    l1_node.add_to_mempool(tx)

    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": tx.id})},
    )
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RECEIPT in resp.headers
    pr = _decode_b64url_json(resp.headers[HEADER_PAYMENT_RECEIPT])
    assert pr["status"] == "success" and pr["intent"] == "charge"
    assert pr["reference"] == tx.id and pr["challengeId"] == charge["id"]
    assert _verify_bip340_receipt(pr["receipt"], resp.content)
    async with sessionmaker() as session:
        (row,) = (await session.execute(select(Settlement))).scalars().all()
    assert (row.merchant_amount_sompi, row.fee_amount_sompi) == (merchant, fee)
    assert row.k402_payment_id == offer.payment_id


@pytest.mark.parametrize("short", ["merchant", "fee"])
async def test_mpp_txid_one_sompi_short_of_quote_is_402_without_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
    short: str,
) -> None:
    charge, details, _ = await _charge_402(client, monkeypatch)
    merchant, fee = int(details["merchantAmountSompi"]), int(details["feeAmountSompi"])
    if short == "merchant":
        merchant -= 1
    else:
        fee -= 1
    tx = build_memo_tx([(details["merchantAddress"], merchant), (details["feeAddress"], fee)], details["memo"])
    l1_node.add_to_mempool(tx)
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": tx.id})},
    )
    assert resp.status_code == 402, resp.text
    if short == "merchant":
        assert resp.json()["error"] == "underpaid"
    assert HEADER_PAYMENT_RECEIPT not in resp.headers
    assert "charge" in _parse_www_authenticate_headers(resp)


async def test_mpp_txid_paying_the_tagged_k402_amounts_is_not_accepted_as_the_mpp_quote(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge, _, offer = await _charge_402(client, monkeypatch)
    tx = build_memo_tx(hotwallet_outputs(offer), _decode_b64url_json(charge["request"])["methodDetails"]["memo"])
    l1_node.add_to_mempool(tx)
    resp = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": tx.id})},
    )
    assert resp.status_code == 402, resp.text
    assert HEADER_PAYMENT_RECEIPT not in resp.headers


async def test_mpp_txid_replay_same_rail_and_cross_rail_k402_is_409(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    charge, details, _ = await _charge_402(client, monkeypatch)
    tx = build_memo_tx(_quoted_outputs(details), details["memo"])
    l1_node.add_to_mempool(tx)
    first = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": tx.id})},
    )
    assert first.status_code == 200, first.text

    fresh402 = await client.get("/p/weather")
    fresh_charge = _parse_www_authenticate_headers(fresh402)["charge"]
    same_rail = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(fresh_charge, {"type": "txid", "txid": tx.id})},
    )
    assert same_rail.status_code == 409, same_rail.text
    assert HEADER_PAYMENT_RECEIPT not in same_rail.headers

    fresh_offer = _k402_offer_from_402(await client.get("/p/weather"))
    cross_rail = await client.get(
        "/p/weather", headers={HEADER_K402_PAYMENT: "kaspa-utxo " + tx.id + " " + fresh_offer.payment_id}
    )
    assert cross_rail.status_code == 409, cross_rail.text
    assert HEADER_PAYMENT_RECEIPT not in cross_rail.headers


async def test_k402_settled_txid_replayed_via_mpp_is_409_and_k402_keeps_its_tagged_amounts(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.proxy.new_k402_tag", lambda: 439_518)
    resp402 = await client.get("/p/weather")
    offer = _k402_offer_from_402(resp402)
    details = _decode_b64url_json(_parse_www_authenticate_headers(resp402)["charge"]["request"])["methodDetails"]

    # k402 keeps verifying its own tagged offer: the untagged MPP amounts are underpaid on the k402 rail.
    untagged = build_tx(
        [
            (details["merchantAddress"], int(details["merchantAmountSompi"])),
            (details["feeAddress"], int(details["feeAmountSompi"])),
        ]
    )
    l1_node.add_to_mempool(untagged)
    k402_untagged = await client.get(
        "/p/weather", headers={HEADER_K402_PAYMENT: "kaspa-utxo " + untagged.id + " " + offer.payment_id}
    )
    assert k402_untagged.status_code == 402, k402_untagged.text

    tx = build_tx(hotwallet_outputs(offer))
    l1_node.add_to_mempool(tx)
    paid = await client.get("/p/weather", headers={HEADER_K402_PAYMENT: "kaspa-utxo " + tx.id + " " + offer.payment_id})
    assert paid.status_code == 200, paid.text

    fresh_charge = _parse_www_authenticate_headers(await client.get("/p/weather"))["charge"]
    replay = await client.get(
        "/p/weather",
        headers={HEADER_AUTHORIZATION: _encode_credential(fresh_charge, {"type": "txid", "txid": tx.id})},
    )
    assert replay.status_code == 409, replay.text
    assert HEADER_PAYMENT_RECEIPT not in replay.headers


# ---------------------------------------------------------------- MPP txid payload binding (kasgate:v1:<memo>)


async def _fresh_charge(client: httpx.AsyncClient, slug: str = "weather") -> dict[str, str]:
    resp402 = await client.get(f"/p/{slug}")
    assert resp402.status_code == 402, resp402.text
    return _parse_www_authenticate_headers(resp402)["charge"]


async def _pay_txid(
    client: httpx.AsyncClient, charge: dict[str, str], tx_id: str, slug: str = "weather"
) -> httpx.Response:
    return await client.get(
        f"/p/{slug}",
        headers={HEADER_AUTHORIZATION: _encode_credential(charge, {"type": "txid", "txid": tx_id})},
    )


def _assert_paid_with_receipt(resp: httpx.Response) -> None:
    assert resp.status_code == 200, resp.text
    assert HEADER_PAYMENT_RECEIPT in resp.headers
    pr = _decode_b64url_json(resp.headers[HEADER_PAYMENT_RECEIPT])
    assert pr["status"] == "success" and pr["intent"] == "charge"
    assert _verify_bip340_receipt(pr["receipt"], resp.content)


async def test_victim_mempool_txid_cannot_be_redeemed_on_another_challenge_same_endpoint(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    charge_a, details_a, _ = await _charge_402(client, monkeypatch)
    victim = build_memo_tx(_quoted_outputs(details_a), details_a["memo"])
    l1_node.add_to_mempool(victim)

    charge_b = await _fresh_charge(client)
    details_b = _decode_b64url_json(charge_b["request"])["methodDetails"]
    assert details_b["memo"] != details_a["memo"]
    assert _quoted_outputs(details_b) == _quoted_outputs(details_a)  # same price: identical outputs
    stolen = await _pay_txid(client, charge_b, victim.id)
    assert stolen.status_code == 402, stolen.text
    assert HEADER_PAYMENT_RECEIPT not in stolen.headers

    # The refused attempt released its locks: the victim still settles challenge A.
    _assert_paid_with_receipt(await _pay_txid(client, charge_a, victim.id))


async def test_victim_mempool_txid_cannot_be_redeemed_on_another_endpoint_same_merchant_and_price(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    async with sessionmaker() as session:
        base = await session.get(Endpoint, seeded.endpoint_id)
        assert base is not None
        session.add(
            Endpoint(
                merchant_id=base.merchant_id,
                slug="other",
                name="Other API",
                upstream_url=base.upstream_url,
                upstream_headers_encrypted=base.upstream_headers_encrypted,
                price_currency=base.price_currency,
                price_sompi=base.price_sompi,
                allowed_methods=["GET", "POST"],
                is_active=True,
            )
        )
        await session.commit()
    charge_a, details_a, _ = await _charge_402(client, monkeypatch)
    victim = build_memo_tx(_quoted_outputs(details_a), details_a["memo"])
    l1_node.add_to_mempool(victim)

    charge_other = await _fresh_charge(client, "other")
    details_other = _decode_b64url_json(charge_other["request"])["methodDetails"]
    assert _quoted_outputs(details_other) == _quoted_outputs(details_a)
    stolen = await _pay_txid(client, charge_other, victim.id, "other")
    assert stolen.status_code == 402, stolen.text
    assert HEADER_PAYMENT_RECEIPT not in stolen.headers

    _assert_paid_with_receipt(await _pay_txid(client, charge_a, victim.id))


@pytest.mark.parametrize(
    "payload",
    [None, b"", b"kasgate:v1:00000000000000000000000000000000", b"unrelated"],
    ids=["missing", "empty", "other-memo", "unrelated"],
)
async def test_mpp_txid_without_the_matching_memo_payload_is_402_without_receipt(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes | None,
) -> None:
    charge, details, _ = await _charge_402(client, monkeypatch)
    tx = build_memo_tx(_quoted_outputs(details), None, payload=payload)
    l1_node.add_to_mempool(tx)
    resp = await _pay_txid(client, charge, tx.id)
    assert resp.status_code == 402, resp.text
    assert HEADER_PAYMENT_RECEIPT not in resp.headers
    assert "charge" in _parse_www_authenticate_headers(resp)


async def test_accepted_mpp_txid_payload_is_read_from_the_indexer(
    client: httpx.AsyncClient,
    seeded: Seed,
    l1_node: FakeNode,
    monkeypatch: pytest.MonkeyPatch,
    override_settings: SettingsOverride,
) -> None:
    """Once accepted, the transaction is only in the UTXO index, so its payload comes from the REST indexer."""
    override_settings(receipt_signing_key=TEST_RECEIPT_SECRET_HEX)
    charge_a, details_a, _ = await _charge_402(client, monkeypatch)
    victim = build_memo_tx(_quoted_outputs(details_a), details_a["memo"])
    l1_node.accept_into_utxo_index(victim)
    indexed: dict[str, str | None] = {victim.id: (b"kasgate:v1:" + details_a["memo"].encode()).hex()}

    async def fake_indexed_payload(self: Any, tx_id: str) -> str | None:
        return indexed.get(tx_id)

    monkeypatch.setattr(KaspaEngine, "_indexed_tx_payload", fake_indexed_payload)

    charge_b = await _fresh_charge(client)
    stolen = await _pay_txid(client, charge_b, victim.id)
    assert stolen.status_code == 402, stolen.text
    assert HEADER_PAYMENT_RECEIPT not in stolen.headers

    indexed[victim.id] = None  # an accepted transaction without a payload is refused
    no_payload = await _pay_txid(client, charge_a, victim.id)
    assert no_payload.status_code == 402, no_payload.text
    assert HEADER_PAYMENT_RECEIPT not in no_payload.headers

    indexed[victim.id] = (b"kasgate:v1:" + details_a["memo"].encode()).hex()
    _assert_paid_with_receipt(await _pay_txid(client, charge_a, victim.id))
