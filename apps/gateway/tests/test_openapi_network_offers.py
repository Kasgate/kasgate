"""Validate real payment offers against the OpenAPI document served for each network."""

import base64
import json
from typing import Any

import httpx
import pytest
import yaml
from kaspa import PrivateKey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.models import Endpoint, Merchant
from app.proxy import build_prepaid_offer
from app.schemas import PrepaidOffer
from tests.conftest import Seed
from tests.test_openapi_runtime_responses import errors, resolve


def check(value: Any, document: dict[str, Any], schema: Any) -> None:
    assert errors(value, schema, document=document) == [], value


async def served_docs(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    js = await client.get("/v1/openapi.json")
    text = await client.get("/v1/openapi.yaml")
    assert js.status_code == text.status_code == 200
    from_json: dict[str, Any] = js.json()
    from_yaml: dict[str, Any] = yaml.safe_load(text.text)
    assert from_json == from_yaml
    return [from_json, from_yaml]


@pytest.mark.parametrize("network", ["kaspa:mainnet", "kaspa:testnet-10"])
async def test_payment_and_prepaid_offers_match_network_openapi(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    network: str,
) -> None:
    settings = get_settings()
    if network == "kaspa:mainnet":
        monkeypatch.setattr(settings, "kaspa_network", network)
        monkeypatch.setattr(
            settings, "kasgate_treasury_address", PrivateKey("0c" * 32).to_address("mainnet").to_string()
        )
        async with sessionmaker() as session:
            merchant = await session.get(Merchant, seeded.merchant_id)
            assert merchant is not None
            merchant.kaspa_address = PrivateKey("0b" * 32).to_address("mainnet").to_string()
            await session.commit()
    assert settings.kaspa_network == network
    label = network.split(":")[1]
    other = "testnet-10" if label == "mainnet" else "mainnet"

    response = await client.get(f"/p/{seeded.slug}")
    assert response.status_code == 402, response.text
    body = response.json()
    header = response.headers["PAYMENT-REQUIRED"]
    envelope = json.loads(base64.b64decode(header))

    async with sessionmaker() as session:
        endpoint = await session.get(Endpoint, seeded.endpoint_id)
        assert endpoint is not None
        merchant = await session.get(Merchant, seeded.merchant_id)
        assert merchant is not None
        endpoint.prepaid_only = True
        assert merchant.kaspa_address is not None and endpoint.price_sompi is not None
        built = build_prepaid_offer(endpoint, merchant.kaspa_address, endpoint.price_sompi).model_dump(mode="json")
        await session.commit()

    prepaid_response = await client.get(f"/p/{seeded.slug}")
    assert prepaid_response.status_code == 402, prepaid_response.text
    prepaid_body = prepaid_response.json()
    prepaid_offers = [o for o in prepaid_body["accepts"] if o["scheme"] == "kasgate-prepaid-v1"]
    assert prepaid_offers == [built]
    assert built["fundAndPayUrl"] == f"{settings.public_base_url}/v1/prepaid/fund-and-pay"

    by_scheme: dict[str, list[dict[str, Any]]] = {}
    for offer in body["accepts"]:
        by_scheme.setdefault(offer["scheme"], []).append(offer)
    assert "kaspa-utxo" in by_scheme, body

    for document in await served_docs(client):
        schemas = document["components"]["schemas"]
        documented = resolve(document["paths"]["/p/{slug}"]["get"]["responses"]["402"], document)
        response_schema = documented["content"]["application/json"]["schema"]
        check(body, document, response_schema)
        check(prepaid_body, document, response_schema)
        check(envelope, document, {"$ref": "#/components/schemas/PaymentRequiredEnvelope"})

        k402 = schemas["K402UtxoOffer"]
        assert k402["properties"]["network"]["enum"] == [label]
        for offer in by_scheme["kaspa-utxo"]:
            check(offer, document, k402)
            assert offer["network"] == label
            assert errors({**offer, "network": other}, k402, document=document)

        prepaid_schema = schemas["PrepaidOffer"]
        assert set(prepaid_schema["properties"]) == set(PrepaidOffer.model_fields)
        check(built, document, prepaid_schema)
        assert built["network"] == network
        check({**built, "fundAndPayUrl": None}, document, prepaid_schema)
        assert errors({**built, "fundAndPayUrl": 123}, prepaid_schema, document=document)
        assert errors({**built, "unlistedField": True}, prepaid_schema, document=document)
        missing = dict(built)
        del missing["amount"]
        assert errors(missing, prepaid_schema, document=document)
        assert errors({**built, "network": f"kaspa:{other}"}, prepaid_schema, document=document)


@pytest.mark.parametrize("authorization", [None, "Bearer invalid"])
async def test_merchant_unauthorized_matches_every_documented_route(
    client: httpx.AsyncClient, authorization: str | None
) -> None:
    document = (await client.get("/v1/openapi.json")).json()
    headers = {} if authorization is None else {"Authorization": authorization}
    checked = 0
    expected = {"$ref": "#/components/schemas/MerchantUnauthorizedError"}
    for path, item in document["paths"].items():
        for method, operation in item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            documented = operation.get("responses", {}).get("401")
            if documented is None:
                continue
            documented = resolve(documented, document)
            schema = documented.get("content", {}).get("application/json", {}).get("schema")
            if schema != expected:
                continue
            url = path
            while "{" in url:
                start = url.index("{")
                end = url.index("}", start)
                url = url[:start] + "00000000-0000-0000-0000-000000000001" + url[end + 1 :]
            response = await client.request(method.upper(), url, headers=headers)
            assert response.status_code == 401, (method, path, response.status_code, response.text)
            check(response.json(), document, schema)
            assert set(response.json()) == {"detail"}
            assert response.headers["www-authenticate"] == "Bearer"
            checked += 1
    assert checked == 44
