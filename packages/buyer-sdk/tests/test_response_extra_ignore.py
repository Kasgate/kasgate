"""Server response models ignore unknown keys; typed and required fields stay strict."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from conftest import NONCE, PAYER, PRICE, challenge, future
from pydantic import ValidationError

import kasgate_client as sdk
from kasgate_client.protocol import PaymentRequiredExtra
from kasgate_client.receipt import CANONICAL_FIELDS

FIXTURE_DIR = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "kasgate-receipt-v1"
RECEIPT = json.loads((FIXTURE_DIR / "receipt.json").read_text())
PUBKEY = json.loads((FIXTURE_DIR / "keypair.json").read_text())["pubkey"]
BODY = (FIXTURE_DIR / "body").read_bytes()

MERCHANT_ID = "11111111-2222-3333-4444-555555555555"
CREDIT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
TX_ID = "ab" * 32
DEBIT_NONCE = "cd" * 16

PAYMENT_REQUIRED = challenge().model_dump(mode="json")
PLATFORM_FEE = PAYMENT_REQUIRED["platformFee"]
PAYMENT_REQUIRED_EXTRA = {"kasUsdRate": "0.125", "quotedAt": future().isoformat()}
PAYMENT_RESPONSE = {
    "txId": TX_ID,
    "settled": True,
    "network": "kaspa:testnet-10",
    "usdValueAtSettlement": "1.23456789",
}
CREDIT_HINT = {
    "creditId": uuid.UUID(CREDIT_ID),
    "kind": "failed_delivery_credit",
    "txId": TX_ID,
    "merchantId": uuid.UUID(MERCHANT_ID),
    "creditSompi": "40000000",
    "balanceSompi": "40000000",
    "reason": "attempts_exhausted",
}
CREDIT_CHALLENGE = {
    "nonce": NONCE,
    "message": "m",
    "action": "credits",
    "slug": "demo",
    "merchant_id": str(MERCHANT_ID),
    "payer_address": PAYER,
    "amount_sompi": "0",
    "refund_id": None,
    "expires_at": future().isoformat(),
}
CREDIT_ITEM = {
    "credit_id": CREDIT_ID,
    "tx_id": TX_ID,
    "slug": "demo",
    "credit_sompi": "40000000",
    "shortfall_sompi": "0",
    "reason": "attempts_exhausted",
    "created_at": "2026-12-03T09:15:00+00:00",
}
CREDIT_STATUS = {
    "merchant_id": str(MERCHANT_ID),
    "credited_sompi": "0",
    "credit_balance_sompi": "0",
    "refundable_sompi": "0",
    "credit_count": 0,
    "credits": [],
    "next_cursor": None,
}
RECEIPT_PUBKEY = {
    "key_id": RECEIPT["key_id"],
    "pubkey": PUBKEY,
    "valid_from": "2026-01-01T00:00:00.000Z",
    "valid_until": None,
}
CATALOG_ENDPOINT = {
    "slug": "weather-abc",
    "name": "Weather",
    "description": "forecasts",
    "methods": ["GET"],
    "price_sompi": PRICE,
    "network": "kaspa:testnet-10",
    "schemes": ["kaspa-exact-v1"],
    "paid_url": "http://gateway.test/p/weather-abc",
    "input_schema": None,
}
CATALOG_PAGE = {
    "catalog_version": 1,
    "x402_version": 2,
    "scheme": "kaspa-exact-v1",
    "asset": "KAS",
    "network": "kaspa:testnet-10",
    "gateway_base_url": "http://gateway.test",
    "items": [CATALOG_ENDPOINT],
    "next_cursor": None,
    "limit": 50,
}
PREPAID_RECEIPT = {
    "debitId": CREDIT_ID,
    "nonce": DEBIT_NONCE,
    "amountSompi": str(PRICE),
    "balanceSompi": "0",
    "status": "debited",
}
TRIAL_OFFER = {
    "scheme": "kasgate-trial-v1",
    "freeTrialCalls": 3,
    "challengeUrl": "http://gateway.test/v1/trials/challenge",
    "statusUrl": "http://gateway.test/v1/trials/status?slug=weather",
}
TRIAL_RECEIPT = {
    "trialCallId": CREDIT_ID,
    "nonce": DEBIT_NONCE,
    "limit": 3,
    "remaining": 2,
    "status": "used",
}

# (model, valid payload, required field to drop, required field to mistype)
CASES: list[tuple[type, dict[str, Any], str, str]] = [
    (sdk.PlatformFee, PLATFORM_FEE, "feeTo", "feeAmount"),
    (PaymentRequiredExtra, PAYMENT_REQUIRED_EXTRA, "kasUsdRate", "quotedAt"),
    (sdk.PaymentRequired, PAYMENT_REQUIRED, "nonce", "amount"),
    (sdk.PaymentResponse, PAYMENT_RESPONSE, "txId", "settled"),
    (sdk.FailedDeliveryCreditHint, CREDIT_HINT, "creditId", "creditSompi"),
    (sdk.CreditStatusChallenge, CREDIT_CHALLENGE, "nonce", "amount_sompi"),
    (sdk.BuyerCreditItem, CREDIT_ITEM, "credit_id", "credit_sompi"),
    (sdk.BuyerCreditStatus, CREDIT_STATUS, "merchant_id", "credit_count"),
    (sdk.ReceiptSigningPubkey, RECEIPT_PUBKEY, "key_id", "pubkey"),
    (sdk.DeliveryReceipt, RECEIPT, "endpoint_slug", "response_status"),
    (sdk.CatalogEndpoint, CATALOG_ENDPOINT, "slug", "price_sompi"),
    (sdk.CatalogPage, CATALOG_PAGE, "network", "limit"),
    (sdk.PrepaidReceipt, PREPAID_RECEIPT, "debitId", "amountSompi"),
    (sdk.TrialOffer, TRIAL_OFFER, "challengeUrl", "freeTrialCalls"),
    (sdk.TrialReceipt, TRIAL_RECEIPT, "trialCallId", "remaining"),
]


@pytest.mark.parametrize(
    ("model", "payload", "missing", "mistyped"),
    CASES,
    ids=[model.__name__ for model, *_ in CASES],
)
def test_response_model_ignores_unknown_keys_and_keeps_fields_strict(
    model: type, payload: dict[str, Any], missing: str, mistyped: str
) -> None:
    parsed = model.model_validate({**payload, "unexpected_field": "x"})
    assert "unexpected_field" not in parsed.model_dump()
    with pytest.raises(ValidationError):
        model.model_validate({k: v for k, v in payload.items() if k != missing})
    with pytest.raises(ValidationError):
        model.model_validate({**payload, mistyped: object()})


def test_verify_receipt_signs_and_checks_only_canonical_fields() -> None:
    inflated = {**RECEIPT, "unexpected_field": "x", "gateway_signature": RECEIPT["gateway_signature"]}
    parsed = sdk.verify_receipt(inflated, BODY, PUBKEY)
    assert parsed.canonical_dict() == {name: RECEIPT[name] for name in CANONICAL_FIELDS}
    assert "unexpected_field" not in parsed.model_dump()
    assert "unexpected_field" not in parsed.canonical_dict()
    # A missing or mistyped canonical field still fails before any signature check.
    with pytest.raises(sdk.ReceiptInvalid):
        sdk.verify_receipt({k: v for k, v in RECEIPT.items() if k != "txid"}, BODY, PUBKEY)
    with pytest.raises(sdk.ReceiptInvalid):
        sdk.verify_receipt({**RECEIPT, "response_status": "200"}, BODY, PUBKEY)


def test_request_models_we_build_still_forbid_unknown_keys() -> None:
    signature = {
        "txId": TX_ID,
        "rawTx": "{}",
        "payerAddress": PAYER,
        "nonce": NONCE,
        "payerProof": "ab" * 64,
    }
    with pytest.raises(ValidationError):
        sdk.PaymentSignature.model_validate({**signature, "unexpected_field": "x"})
    with pytest.raises(ValidationError):
        sdk.CreditStatusRequest.model_validate({"nonce": NONCE, "signature": "ab" * 64, "unexpected_field": 1})
    with pytest.raises(ValidationError):
        sdk.PrepaidDebitHeader.model_validate({"nonce": DEBIT_NONCE, "signature": "ab" * 64, "unexpected_field": 1})
    with pytest.raises(ValidationError):
        sdk.TrialCallHeader.model_validate({"nonce": DEBIT_NONCE, "signature": "ab" * 64, "unexpected_field": 1})
    with pytest.raises(ValidationError):
        sdk.DiscoverResult.model_validate(
            {
                "catalog": CATALOG_PAGE,
                "max_price_sompi": PRICE,
                "unexpected_field": 1,
            }
        )


