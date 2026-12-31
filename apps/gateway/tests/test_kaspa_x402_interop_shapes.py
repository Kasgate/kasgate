"""Kaspa x402 standard interop: accepted requirement/payload shapes, X-PAYMENT header, and no-redirects."""

import base64
import json
from typing import Any

import httpx
from kaspa import PrivateKey

from app.schemas import HEADER_PAYMENT_RESPONSE, HEADER_PAYMENT_SIGNATURE, HEADER_X_PAYMENT
from app.x402_v2 import ExactV2PaymentPayload, ExactV2Requirements
from tests.conftest import MERCHANT_ADDRESS, PRICE_SOMPI, Seed, StubEngine, Upstream
from tests.exact_v2_support import ExactPaymentSpec, Funding, build_payment
from tests.test_proxy_exact_v2 import BASE, fetch_envelope


def _encode(payload: dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()


def _make_payment(offer: ExactV2Requirements, *, path: str, funding_tx: str) -> tuple[dict[str, Any], str]:
    built = build_payment(
        ExactPaymentSpec(
            requirement=offer,
            url=f"{BASE}{path}",
            fundings=[Funding(amount=PRICE_SOMPI + 500_000_000, key=PrivateKey("04" * 32), tx_id=funding_tx)],
        )
    )
    return built.payload, built.tx_id


async def test_exact_v2_accepts_optional_resource_and_extra_extensions(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine
) -> None:
    offer = (await fetch_envelope(client, "/p/weather")).exact_v2()
    assert offer is not None
    payload, tx_id = _make_payment(offer, path="/p/weather", funding_tx="51" * 32)
    payload["resource"] = {
        "url": f"{BASE}/p/weather",
        "description": "Weather endpoint",
        "mimeType": "application/json",
    }
    payload["extensions"]["clawdmarket-trace"] = {"info": {"traceId": "abc-123"}}

    parsed = ExactV2PaymentPayload.model_validate(payload)
    assert parsed.resource is not None and parsed.resource.url == f"{BASE}/p/weather"
    assert parsed.payment_identifier is not None

    paid = await client.get("/p/weather", headers={HEADER_PAYMENT_SIGNATURE: _encode(payload)})
    assert paid.status_code == 200, paid.text
    assert HEADER_PAYMENT_RESPONSE in paid.headers
    assert stub_engine.calls == [tx_id]


def test_exact_v2_extra_accepts_optional_standard_fields() -> None:
    base = ExactV2Requirements.for_merchant(
        network="kaspa:testnet-10",
        amount_sompi=PRICE_SOMPI,
        pay_to=MERCHANT_ADDRESS,
        max_timeout_seconds=120,
    ).wire()
    base["extra"]["assetKind"] = "native"
    base["extra"]["assetDecimals"] = 8
    base["extra"]["paymentOutputIndex"] = 0

    parsed = ExactV2Requirements.model_validate(base)
    assert parsed.extra.assetKind == "native"
    assert parsed.extra.assetDecimals == 8
    assert parsed.extra.paymentOutputIndex == 0


async def test_x_payment_header_accepted_and_stripped_from_upstream(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine, upstream: Upstream
) -> None:
    offer = (await fetch_envelope(client, "/p/weather")).exact_v2()
    assert offer is not None
    payload, tx_id = _make_payment(offer, path="/p/weather", funding_tx="52" * 32)

    paid = await client.get("/p/weather", headers={HEADER_X_PAYMENT: _encode(payload)})
    assert paid.status_code == 200, paid.text
    assert HEADER_PAYMENT_RESPONSE in paid.headers
    assert stub_engine.calls == [tx_id]

    upstream_headers = {k.lower() for k in upstream.requests[-1].headers}
    assert "x-payment" not in upstream_headers
    assert "payment-signature" not in upstream_headers


async def test_both_payment_signature_and_x_payment_rejected(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine
) -> None:
    offer = (await fetch_envelope(client, "/p/weather")).exact_v2()
    assert offer is not None
    payload, _ = _make_payment(offer, path="/p/weather", funding_tx="53" * 32)
    encoded = _encode(payload)

    resp = await client.get(
        "/p/weather",
        headers={HEADER_PAYMENT_SIGNATURE: encoded, HEADER_X_PAYMENT: encoded},
    )
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_payment_header"
    assert stub_engine.calls == []


async def test_gateway_never_redirects_unpaid_or_paid_requests(
    client: httpx.AsyncClient, seeded: Seed, stub_engine: StubEngine
) -> None:
    for path in ("/p/weather", "/p/weather/"):
        unpaid = await client.get(path, follow_redirects=False)
        assert unpaid.status_code == 402
        assert "location" not in {k.lower() for k in unpaid.headers}

    offer = (await fetch_envelope(client, "/p/weather/")).exact_v2()
    assert offer is not None
    payload, tx_id = _make_payment(offer, path="/p/weather/", funding_tx="54" * 32)
    paid = await client.get(
        "/p/weather/",
        headers={HEADER_PAYMENT_SIGNATURE: _encode(payload)},
        follow_redirects=False,
    )
    assert paid.status_code == 200, paid.text
    assert "location" not in {k.lower() for k in paid.headers}
    assert stub_engine.calls == [tx_id]
