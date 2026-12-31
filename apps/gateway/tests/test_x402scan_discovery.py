"""x402scan discovery: resolvable OpenAPI references, challenge timeouts and bazaar metadata."""

import base64
import json
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import openapi_discovery
from app.config import get_settings
from app.utility_feeds import WeatherFeed
from tests.conftest import PAYER_ADDRESS, Seed, SettingsOverride, seed_endpoint


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    openapi_discovery.clear_discovery_cache()
    yield
    openapi_discovery.clear_discovery_cache()


def _resolve(document: Any, ref: str) -> Any:
    assert ref.startswith("#/"), ref
    current = document
    for part in unquote(ref[2:]).split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        current = current[int(key)] if isinstance(current, list) else current[key]
    return current


def _references(value: Any) -> list[str]:
    if isinstance(value, dict):
        found = [value["$ref"]] if isinstance(value.get("$ref"), str) else []
        for item in value.values():
            found.extend(_references(item))
        return found
    if isinstance(value, list):
        return [ref for item in value for ref in _references(item)]
    return []


def _envelope(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 402, response.text
    data: dict[str, Any] = json.loads(base64.b64decode(response.headers["PAYMENT-REQUIRED"]))
    return data


async def test_served_openapi_references_all_resolve(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get("/openapi.json")
    assert response.status_code == 200
    document = response.json()
    refs = _references(document)
    assert refs
    for ref in refs:
        _resolve(document, ref)

    schema = document["paths"]["/v1/endpoints/import"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    currency = schema["properties"]["default_price_currency"]
    currency_ref = next(iter(_references(currency)))
    assert currency_ref == "#/components/schemas/PriceCurrency"
    assert _resolve(document, currency_ref)["enum"] == ["KAS", "USD"]
    selection_refs = _references(schema["properties"]["selections"])
    selection = _resolve(document, selection_refs[0])
    assert selection["required"] == ["method", "path"]


def test_embedded_definitions_keep_recursive_and_conflicting_schemas() -> None:
    embedded = {
        "properties": {"root": {"$ref": "#/$defs/Node"}},
        "$defs": {
            "Node": {
                "type": "object",
                "properties": {"child": {"$ref": "#/$defs/Node"}},
            }
        },
    }
    base = {
        "components": {"schemas": {"Node": {"type": "string"}}},
        "paths": {
            "/example": {
                "post": {
                    "security": [],
                    "requestBody": {"content": {"application/json": {"schema": embedded}}},
                }
            }
        },
    }
    document = openapi_discovery.enrich_document(base, get_settings(), None)
    schema = document["paths"]["/example"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert document["components"]["schemas"]["Node"] == {"type": "string"}
    node = _resolve(document, schema["properties"]["root"]["$ref"])
    assert node["type"] == "object"
    assert _resolve(document, node["properties"]["child"]["$ref"]) == node
    assert "$defs" in embedded


@pytest.mark.parametrize("lifetime", [None, 75])
async def test_v1_timeout_matches_enforced_challenge_expiry(
    client: httpx.AsyncClient,
    seeded: Seed,
    redis: Any,
    override_settings: SettingsOverride,
    lifetime: int | None,
) -> None:
    if lifetime is not None:
        override_settings(payment_max_age_seconds=lifetime)
    expected = lifetime or 120
    response = await client.get("/p/weather")
    header = _envelope(response)
    body = response.json()
    for accepts in (header["accepts"], body["accepts"]):
        v1 = next(item for item in accepts if item["scheme"] == "kaspa-exact-v1")
        assert v1["maxTimeoutSeconds"] == expected

    nonce = header["nonce"]
    stored = json.loads(await redis.get(f"kasgate:nonce:{nonce}"))
    assert stored["required"]["maxTimeoutSeconds"] == expected
    ttl = await redis.ttl(f"kasgate:nonce:{nonce}")
    assert expected - 5 <= ttl <= expected

    document = (await client.get("/openapi.json")).json()
    discovery = document["paths"]["/p/weather"]["get"]["x-payment-info"]["accepts"]
    assert discovery[0]["scheme"] == "kaspa-exact-v1"
    assert discovery[0]["maxTimeoutSeconds"] == expected
    for path in ("/v1/catalog/weather",):
        assert (await client.get(path)).json()["maxTimeoutSeconds"] == expected
    directory = (await client.get("/v1/directory")).json()
    assert directory["endpoints"][0]["maxTimeoutSeconds"] == expected
    known = (await client.get("/.well-known/x402")).json()
    assert known["items"][0]["maxTimeoutSeconds"] == expected


async def test_bazaar_schemas_follow_existing_listing_data(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await seed_endpoint(sessionmaker, slug="weather", methods=["GET", "POST"])
    await seed_endpoint(sessionmaker, slug="merchant-data", methods=["GET", "POST"], address=PAYER_ADDRESS)
    catalog = (await client.get("/v1/catalog/weather")).json()
    document = (await client.get("/openapi.json")).json()
    weather_output = WeatherFeed.model_json_schema(mode="serialization", by_alias=True)

    for method in ("GET", "POST"):
        response = await client.request(method, "/p/weather")
        header = _envelope(response)
        bazaar = header["extensions"]["bazaar"]
        assert response.json()["extensions"]["bazaar"] == bazaar
        assert document["paths"]["/p/weather"][method.lower()]["x-bazaar"] == bazaar
        props = bazaar["schema"]["properties"]
        assert bazaar["info"]["input"]["method"] == method
        assert props["input"]["properties"]["queryParams"] == catalog["input_schema"]
        output = props["output"]["properties"]["example"]
        assert set(output["properties"]) == set(weather_output["properties"])
        assert "$ref" not in json.dumps(output)
        assert bazaar["schema"]["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        input_contract = props["input"]
        assert input_contract["type"] == "object"
        assert input_contract["properties"]["type"] == {"type": "string", "const": "http"}
        assert input_contract["properties"]["method"] == {"type": "string", "enum": [method]}
        assert set(input_contract["required"]) <= set(bazaar["info"]["input"])
        assert bazaar["info"]["output"] == {"type": "json"}
        assert props["output"]["required"] == ["type"]

        operation = document["paths"]["/p/weather"][method.lower()]
        assert operation["responses"]["200"]["content"]["application/json"]["schema"] == output

    directory = (await client.get("/v1/directory")).json()
    listed = {item["slug"]: item for item in directory["endpoints"]}
    known = (await client.get("/.well-known/x402")).json()
    known_items = {item["slug"]: item for item in known["items"]}
    assert catalog["bazaar"] == listed["weather"]["bazaar"] == known_items["weather"]["bazaar"]

    merchant = (await client.get("/v1/catalog/merchant-data")).json()
    merchant_response = await client.post("/p/merchant-data")
    merchant_bazaar = _envelope(merchant_response)["extensions"]["bazaar"]
    merchant_props = merchant_bazaar["schema"]["properties"]
    assert merchant_props["input"]["properties"]["body"] == merchant["input_schema"]
    assert merchant_props["output"]["properties"]["example"] == {"description": merchant["name"]}
