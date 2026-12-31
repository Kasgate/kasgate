import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from kaspa import PrivateKey
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import openapi_discovery
from app.bazaar import header_bazaar_candidates, header_text
from app.catalog_schemas import BUILTIN_INPUT_SCHEMAS, listing_input_schema
from app.config import get_settings
from app.models import Endpoint
from tests.conftest import OTHER_ADDRESS, PAYER_ADDRESS, Seed, seed_endpoint
from tests.test_openapi_runtime_responses import SPEC, check, errors

GATEWAY = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    openapi_discovery.clear_discovery_cache()
    yield
    openapi_discovery.clear_discovery_cache()


def _decode(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 402, response.text
    data: dict[str, Any] = json.loads(base64.b64decode(response.headers["PAYMENT-REQUIRED"]))
    return data


async def test_quote_response_matches_documented_and_served_schemas(client: httpx.AsyncClient, seeded: Seed) -> None:
    response = await client.get("/v1/quote/weather")
    check(response, 200, "/v1/quote/{slug}")
    body = response.json()
    assert body["maxTimeoutSeconds"] == get_settings().payment_max_age_seconds

    static = (GATEWAY / "app" / "static" / "kasgate-402.v1.yaml").read_bytes()
    canonical = GATEWAY.parents[1] / "docs" / "openapi" / "kasgate-402.v1.yaml"
    if canonical.exists():
        assert canonical.read_bytes() == static
    documented = yaml.safe_load(static)["components"]["schemas"]["QuoteResponse"]
    assert errors(body, documented) == []
    assert errors({**body, "maxTimeoutSeconds": 0}, documented)

    for url in ("/openapi.json", "/v1/openapi.json"):
        served = await client.get(url)
        assert served.status_code == 200, served.text
        field = served.json()["components"]["schemas"]["QuoteResponse"]["properties"]["maxTimeoutSeconds"]
        assert "integer" in json.dumps(field)
    assert "maxTimeoutSeconds" in SPEC["components"]["schemas"]["QuoteResponse"]["properties"]


@pytest.mark.parametrize(
    ("value", "limit", "expected"),
    [
        ("Hello\n\r\t\x01\x7f\x85 world", 300, "Hello world"),
        ("alpha beta gamma delta", 15, "alpha beta"),
        ("abcde\u0301fgh", 5, "abcd"),
        ("ab👩\u200d💻cd", 4, "ab"),
        ("a🇫🇷🇩🇪", 2, "a"),
        ("x" * 400, 300, "x" * 300),
    ],
)
def test_header_text_removes_controls_and_cuts_safely(value: str, limit: int, expected: str) -> None:
    assert header_text(value, limit) == expected


async def test_header_is_shortened_while_discovery_keeps_full_listing(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    description = "Full merchant description.\n\x01 " + "detailed information " * 80
    description = description[:1999] + "x"
    name = "Merchant\x01 name"
    await seed_endpoint(sessionmaker, slug="merchant-text", methods=["GET", "POST"])
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint).where(Endpoint.slug == "merchant-text").values(name=name, description=description)
        )
        await session.commit()

    response = await client.get("/p/merchant-text")
    header = _decode(response)
    assert header["resource"]["description"] == "Merchant name"
    output = header["extensions"]["bazaar"]["schema"]["properties"]["output"]["properties"]["example"]
    assert len(output["description"]) <= 300
    assert output["description"].startswith("Full merchant description. detailed information")
    assert "\n" not in output["description"] and "\x01" not in output["description"]
    assert len(response.headers["PAYMENT-REQUIRED"]) < 8192

    document = (await client.get("/openapi.json")).json()
    operation = document["paths"]["/p/merchant-text"]["get"]
    assert operation["x-bazaar"]["schema"]["properties"]["output"]["properties"]["example"] == {
        "description": description
    }
    for url, key in (("/.well-known/x402", "items"), ("/v1/catalog", "items"), ("/v1/directory", "endpoints")):
        listing = (await client.get(url)).json()
        entry = next(item for item in listing[key] if item["slug"] == "merchant-text")
        assert entry["name"] == name
        assert entry["description"] == description
        assert entry["bazaar"]["schema"]["properties"]["output"]["properties"]["example"] == {
            "description": description
        }


@pytest.mark.parametrize("filler", ["a", '"', "😀", "\x01"])
async def test_worst_case_payment_required_header_stays_under_8_kib(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    filler: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    largest_input = max(
        BUILTIN_INPUT_SCHEMAS,
        key=lambda slug: len(json.dumps(BUILTIN_INPUT_SCHEMAS[slug], ensure_ascii=False).encode()),
    )
    name = (filler + "x" * 9) * 12 if filler == "\x01" else filler * 120
    description = (filler * 10 + "x" * 190) * 10 if filler == "\x01" else filler * 2000
    assert len(name) == 120 and len(description) == 2000
    slug = "m" * 64
    merchant = await seed_endpoint(sessionmaker, slug=slug, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    largest = await seed_endpoint(
        sessionmaker,
        slug=largest_input,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        address=PAYER_ADDRESS,
    )
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint)
            .where(Endpoint.id.in_([merchant.endpoint_id, largest.endpoint_id]))
            .values(name=name, description=description)
        )
        await session.commit()
    domain = await seed_endpoint(sessionmaker, slug="domain-security", methods=["GET", "POST"], address=OTHER_ADDRESS)
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint).where(Endpoint.id == domain.endpoint_id).values(name=name, description=description)
        )
        await session.commit()

    weather = await seed_endpoint(
        sessionmaker,
        slug="weather",
        methods=["GET", "POST"],
        address=PrivateKey("07" * 32).to_address("testnet").to_string(),
    )
    async with sessionmaker() as session:
        await session.execute(
            update(Endpoint).where(Endpoint.id == weather.endpoint_id).values(name=name, description=description)
        )
        await session.commit()

    # The merchant listing has no stored schema; supply the largest allowed built in input schema.
    original = listing_input_schema(largest_input)

    def supplied(item_slug: str, stored: object = None) -> dict[str, Any]:
        return listing_input_schema(largest_input) if item_slug == slug else listing_input_schema(item_slug, stored)

    monkeypatch.setattr("app.bazaar.listing_input_schema", supplied)
    measured: list[int] = []
    for item in (slug, largest_input, "domain-security", "weather"):
        for method in ("GET", "POST"):
            response = await client.request(method, f"/p/{item}")
            data = _decode(response)
            size = len(response.headers["PAYMENT-REQUIRED"].encode("ascii"))
            measured.append(size)
            assert size < 8192, (item, method, size)
            bazaar = data["extensions"]["bazaar"]
            inputs = bazaar["schema"]["properties"]["input"]["properties"]
            assert inputs["method"]["enum"] == [method]
            assert bazaar["info"]["input"]["method"] == method
    assert original["type"] == "object"
    print(f"worst-case PAYMENT-REQUIRED ({filler!r}): {max(measured)} bytes")


def test_oversized_schemas_fall_back_to_generic_header_schemas() -> None:
    huge = {
        "type": "object",
        "properties": {
            f"field_{i}": {"type": "string", "description": "x" * 1000, "enum": ["y" * 200]} for i in range(30)
        },
    }
    endpoint = SimpleNamespace(
        slug="merchant", name="Name", description="Description", input_schema=huge, output_schema=huge
    )
    candidates: list[dict[str, Any]] = header_bazaar_candidates(endpoint, "POST")
    first = candidates[0]["schema"]["properties"]["input"]["properties"]["body"]
    assert len(first["properties"]["field_0"]["description"]) == 300
    last: dict[str, Any] = candidates[-1]["schema"]["properties"]
    assert last["input"]["properties"]["body"] == {"type": "object", "additionalProperties": True}
    assert last["output"]["properties"]["example"] == {"type": "object", "additionalProperties": True}
    assert len(json.dumps(huge)) > 8192
    assert json.dumps(huge).count("x" * 1000) == 30
