"""Network accurate OpenAPI rendering and non null input_schema / example_url on every public listing."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml
from kaspa import PrivateKey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import api_routes, catalog_schemas, directory_playground, openapi_discovery, openapi_spec
from app.config import Settings, get_settings
from tests.conftest import seed_endpoint
from tests.test_openapi_contract import CANONICAL, STATIC_COPY

MAINNET_ADDRESS = "kaspa:pzef8e0msgwqg9ez225j3mrk33zwvmqs2gndugwhqwmk9p465je8ggjzpj9u5"
TESTNET_ADDRESS = "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
MAINNET_TX = "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"
TESTNET_TX = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8"

MAINNET_SLUGS = [
    "kas-price",
    "gatekeeper",
    "kaspa-network",
    "kaspa-address",
    "kaspa-tx",
    "crypto-prices",
    "dns-whois",
    "url-to-markdown",
    "weather",
    "url-screenshot",
    "rss-to-json",
    "web-metadata",
    "pdf-to-markdown",
    "domain-security",
    "kaspa-tx-decode",
    "kaspa-utxos",
]
TESTNET_ONLY_SLUGS = ["demo-httpbin", "kaspa-node-tn10-smoke", "private-402-demo", "kcc20-decode"]
CUSTOM_SLUG = "merchant-custom-api"

LISTING_ROUTES = ["/.well-known/x402", "/v1/catalog", "/v1/directory"]


def _settings(network: str, base: str = "http://gateway.test") -> Settings:
    return get_settings().model_copy(update={"kaspa_network": network, "public_base_url": base})


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Settings:
    settings = _settings(request.param)
    for module in (api_routes, openapi_spec, directory_playground, openapi_discovery):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    openapi_discovery.clear_discovery_cache()
    yield settings
    openapi_discovery.clear_discovery_cache()


async def _seed_all(maker: async_sessionmaker[AsyncSession], slugs: list[str]) -> None:
    for index, slug in enumerate(slugs):
        address = PrivateKey(f"{index + 16:02x}" * 32).to_address("testnet").to_string()
        await seed_endpoint(maker, slug=slug, address=address)


def _entries(path: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    return list(body["endpoints"] if path == "/v1/directory" else body["items"])


def test_canonical_files_are_identical_and_have_no_dagvault() -> None:
    canonical = CANONICAL.read_bytes()
    assert canonical == STATIC_COPY.read_bytes()
    assert b"dagvault" not in canonical.lower()
    assert b"https://gw-testnet.kasgate.app" in canonical


@pytest.mark.parametrize("network", ["kaspa:mainnet"], indirect=True)
async def test_mainnet_openapi_is_network_accurate(client: httpx.AsyncClient, network: Settings) -> None:
    for path, loader in (
        ("/v1/openapi.json", lambda r: r.json()),
        ("/v1/openapi.yaml", lambda r: yaml.safe_load(r.text)),
    ):
        response = await client.get(path)
        assert response.status_code == 200
        text = response.text
        assert "dagvault.io" not in text.lower(), path
        assert "testnet-10 only" not in text.lower(), path
        doc = loader(response)
        assert [s["url"] for s in doc["servers"]] == ["https://gw.kasgate.app"]
        assert "Kaspa Mainnet" in doc["servers"][0]["description"]
        assert "This deployment runs on Kaspa Mainnet" in doc["info"]["description"]
        assert "kaspa:mainnet" not in "" and "Mainnet" in doc["info"]["description"]


@pytest.mark.parametrize("network", ["kaspa:testnet-10"], indirect=True)
async def test_testnet_openapi_is_network_accurate(client: httpx.AsyncClient, network: Settings) -> None:
    for path, loader in (
        ("/v1/openapi.json", lambda r: r.json()),
        ("/v1/openapi.yaml", lambda r: yaml.safe_load(r.text)),
    ):
        response = await client.get(path)
        assert response.status_code == 200
        assert "dagvault.io" not in response.text.lower(), path
        doc = loader(response)
        assert [s["url"] for s in doc["servers"]] == ["https://gw-testnet.kasgate.app"]
        assert "Testnet-10" in doc["servers"][0]["description"]
        assert "Kaspa Testnet-10" in doc["info"]["description"]
    yaml_response = await client.get("/v1/openapi.yaml")
    assert yaml_response.content == CANONICAL.read_bytes()


def test_custom_public_origin_and_dagvault_never_served() -> None:
    custom = openapi_spec.rendered_spec(_settings("kaspa:mainnet", "https://gw.example-host.test"))[1].decode()
    assert "- url: https://gw.example-host.test\n" in custom
    legacy = openapi_spec.rendered_spec(_settings("kaspa:testnet-10", "https://gw-kasgate.dagvault.io"))[1].decode()
    assert "dagvault" not in legacy
    assert "- url: https://gw-testnet.kasgate.app\n" in legacy


@pytest.mark.parametrize(
    ("network", "host", "address", "tx", "site", "slugs"),
    [
        ("kaspa:mainnet", "https://gw.kasgate.app", MAINNET_ADDRESS, MAINNET_TX, "https://kasgate.app", MAINNET_SLUGS),
        (
            "kaspa:testnet-10",
            "https://gw-testnet.kasgate.app",
            TESTNET_ADDRESS,
            TESTNET_TX,
            "https://testnet.kasgate.app",
            MAINNET_SLUGS + TESTNET_ONLY_SLUGS,
        ),
    ],
    indirect=["network"],
)
async def test_every_listing_has_schema_and_example_url(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    network: Settings,
    host: str,
    address: str,
    tx: str,
    site: str,
    slugs: list[str],
) -> None:
    await _seed_all(sessionmaker, [*slugs, CUSTOM_SLUG])
    for path in LISTING_ROUTES:
        response = await client.get(path, params={"limit": 200} if path != "/v1/directory" else None)
        assert response.status_code == 200, (path, response.text)
        entries = {entry["slug"]: entry for entry in _entries(path, response.json())}
        assert set(slugs) | {CUSTOM_SLUG} <= set(entries), (path, sorted(entries))
        for slug, entry in entries.items():
            schema = entry["input_schema"]
            assert isinstance(schema, dict) and schema["type"] == "object", (path, slug, schema)
            assert isinstance(schema["properties"], dict), (path, slug)
            example = entry["example_url"]
            assert isinstance(example, str) and example.startswith(f"{host}/p/{slug}"), (path, slug, example)
            assert "example.com" not in example, (path, slug, example)
            assert "dagvault" not in example, (path, slug, example)
        assert entries["gatekeeper"]["example_url"] == f"{host}/p/gatekeeper/l1/network"
        assert entries[CUSTOM_SLUG]["input_schema"] == catalog_schemas.FALLBACK_INPUT_SCHEMA
        assert entries[CUSTOM_SLUG]["example_url"] == f"{host}/p/{CUSTOM_SLUG}"
        for slug in ("kaspa-address", "kaspa-utxos"):
            query = parse_qs(urlsplit(entries[slug]["example_url"]).query)
            assert query["address"] == [address], (path, slug)
            assert "address" in entries[slug]["input_schema"]["required"]
        for slug, key in (("kaspa-tx", "txid"), ("kaspa-tx-decode", "tx_id")):
            assert parse_qs(urlsplit(entries[slug]["example_url"]).query)[key] == [tx], (path, slug)
        assert parse_qs(urlsplit(entries["pdf-to-markdown"]["example_url"]).query)["url"] == [f"{site}/sample.pdf"]
        assert parse_qs(urlsplit(entries["rss-to-json"]["example_url"]).query)["url"] == [f"{site}/feed.xml"]
        assert entries["url-to-markdown"]["input_schema"]["required"] == ["url"]
        assert entries["weather"]["example_url"] == f"{host}/p/weather?city=Hanoi"
        if "kcc20-decode" in entries:
            assert parse_qs(urlsplit(entries["kcc20-decode"]["example_url"]).query)["tx_id"] == [tx]

    detail = await client.get("/v1/catalog/kaspa-address")
    assert detail.status_code == 200
    assert detail.json()["input_schema"]["required"] == ["address"]
    assert detail.json()["example_url"].startswith(f"{host}/p/kaspa-address?address=")


def test_stored_merchant_schema_and_example_are_preserved() -> None:
    settings = _settings("kaspa:mainnet")
    stored = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    assert catalog_schemas.listing_input_schema(CUSTOM_SLUG, stored) == stored
    assert catalog_schemas.listing_input_schema("weather", stored) == stored
    assert (
        catalog_schemas.listing_example_url(CUSTOM_SLUG, settings, "https://seller.test/p/custom?q=1")
        == "https://seller.test/p/custom?q=1"
    )
    first = catalog_schemas.listing_input_schema(CUSTOM_SLUG)
    first["properties"]["mutated"] = {}
    assert catalog_schemas.listing_input_schema(CUSTOM_SLUG) == catalog_schemas.FALLBACK_INPUT_SCHEMA


@pytest.mark.parametrize("network", ["kaspa:mainnet", "kaspa:testnet-10"], indirect=True)
async def test_paid_proxy_operations_declare_query_parameters(client: httpx.AsyncClient, network: Settings) -> None:
    host = "https://gw.kasgate.app" if network.kaspa_network == "kaspa:mainnet" else "https://gw-testnet.kasgate.app"
    for path in ("/v1/openapi.json", "/v1/openapi.yaml"):
        response = await client.get(path)
        doc = response.json() if path.endswith(".json") else yaml.safe_load(response.text)
        for proxy_path in ("/p/{slug}", "/p/{slug}/{path}"):
            for method, operation in doc["paths"][proxy_path].items():
                params = [doc_param for doc_param in operation.get("parameters", [])]
                resolved = []
                for param in params:
                    if "$ref" in param:
                        name = param["$ref"].rsplit("/", 1)[1]
                        resolved.append(doc["components"]["parameters"][name])
                    else:
                        resolved.append(param)
                query = {p["name"]: p for p in resolved if p["in"] == "query"}
                for expected in ("url", "domain", "address", "txid", "tx_id", "city", "symbols"):
                    assert expected in query, (path, proxy_path, method, expected)
                    assert query[expected]["required"] is False
                    assert "type" in query[expected]["schema"]
                    assert query[expected]["description"]
    discovery = (await client.get("/openapi.json")).json()
    assert discovery["servers"][0]["url"] == host


async def test_discovery_paid_operations_declare_slug_query_parameters(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await _seed_all(sessionmaker, ["kaspa-address", "weather", CUSTOM_SLUG])
    doc = (await client.get("/openapi.json")).json()
    address_op = doc["paths"]["/p/kaspa-address"]["get"]
    query = {p["name"]: p for p in address_op["parameters"] if p["in"] == "query"}
    assert query["address"]["required"] is True
    assert query["address"]["schema"]["type"] == "string"
    assert query["address"]["example"].startswith("kaspatest:")
    assert address_op["x-kasgate-input-schema"]["required"] == ["address"]
    assert address_op["x-kasgate-example-url"].startswith("https://gw-testnet.kasgate.app/p/kaspa-address?address=")
    weather = {p["name"]: p for p in doc["paths"]["/p/weather"]["get"]["parameters"] if p["in"] == "query"}
    assert weather["city"]["required"] is False
    assert weather["city"]["example"] == "Hanoi"
    custom = doc["paths"][f"/p/{CUSTOM_SLUG}"]["get"]
    assert custom["x-kasgate-input-schema"] == catalog_schemas.FALLBACK_INPUT_SCHEMA
    assert not [p for p in custom.get("parameters", []) if p["in"] == "query"]


# ---------------------------------------------------------------- Round 2: network accurate schemas

LIVE_MAINNET_SCHEMAS = [
    "CatalogEndpoint",
    "CatalogPage",
    "DirectoryManifest",
    "ExactV2Requirements",
    "ExactV2SettlementResponse",
    "HealthStatus",
    "KasGateV1Requirements",
    "PayConfig",
    "PayExport",
    "PayOrder",
    "PaySession",
    "PaymentRequired",
    "PaymentRequiredEnvelope",
    "PaymentResponse",
    "PayoutRecord",
    "PrepaidOffer",
    "QuoteResponse",
]
TESTNET_ONLY_SCHEMAS = ["ChannelOffer", "ChannelParams", "K402UtxoOffer"]


def _strings(node: Any) -> list[str]:
    if isinstance(node, dict):
        return [s for key, value in node.items() for s in [str(key), *_strings(value)]]
    if isinstance(node, list):
        return [s for value in node for s in _strings(value)]
    return [node] if isinstance(node, str) else []


def _stale(node: Any) -> list[str]:
    return [
        s for s in _strings(node) if "testnet-10" in s.lower() or "testnet 10" in s.lower() or "kaspatest:" in s.lower()
    ]


def _network_values(schema: dict[str, Any]) -> list[str]:
    network = schema["properties"]["network"]
    if "enum" in network:
        return list(network["enum"])
    return [network["const"]]


async def _served(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
    json_response = await client.get("/v1/openapi.json")
    yaml_response = await client.get("/v1/openapi.yaml")
    assert json_response.status_code == 200 and yaml_response.status_code == 200
    docs = {"json": json_response.json(), "yaml": yaml.safe_load(yaml_response.text)}
    assert docs["json"] == docs["yaml"]
    return docs


@pytest.mark.parametrize("network", ["kaspa:mainnet"], indirect=True)
async def test_mainnet_openapi_schemas_describe_mainnet(client: httpx.AsyncClient, network: Settings) -> None:
    assert len(LIVE_MAINNET_SCHEMAS) == 17
    for kind, doc in (await _served(client)).items():
        schemas = doc["components"]["schemas"]
        for name in LIVE_MAINNET_SCHEMAS:
            assert "kaspa:mainnet" in _network_values(schemas[name]), (kind, name, _network_values(schemas[name]))
            assert "kaspa:testnet-10" not in _network_values(schemas[name]), (kind, name)
            assert not _stale(schemas[name]), (kind, name, _stale(schemas[name]))
        assert not _stale(doc["info"]), kind
        assert not _stale(doc["servers"]), kind
        assert "Kaspa Mainnet" in doc["info"]["description"]
        # Everything outside the explicitly Testnet 10 only channel, covenant and k402 sections is Mainnet clean.
        rest = {key: value for key, value in doc.items() if key not in {"tags", "paths", "components"}}
        assert not _stale(rest), (kind, _stale(rest))
        assert not _stale([tag for tag in doc["tags"] if tag.get("name") != "channels"]), kind
        channel_paths = [
            path for path in doc["paths"] if path.startswith("/v1/channels") or path.startswith("/v1/merchant/channels")
        ]
        assert not _stale({p: item for p, item in doc["paths"].items() if p not in channel_paths}), kind
        components = doc["components"]
        for section, block in components.items():
            if section == "schemas":
                kept = {n: v for n, v in block.items() if n not in TESTNET_ONLY_SCHEMAS}
            elif section == "securitySchemes":
                kept = {n: v for n, v in block.items() if n != "ChannelVoucher"}
            else:
                kept = block
            assert not _stale(kept), (kind, section, _stale(kept))
        # The Testnet 10 only channel and covenant schemas stay scoped to Testnet 10.
        assert schemas["ChannelOffer"]["properties"]["network"]["const"] == "kaspa:testnet-10"
        assert schemas["ChannelParams"]["properties"]["network"]["enum"] == ["testnet-10"]
        assert schemas["K402UtxoOffer"]["properties"]["network"]["enum"] == ["testnet-10"]


@pytest.mark.parametrize("network", ["kaspa:testnet-10"], indirect=True)
async def test_testnet_openapi_schemas_still_describe_testnet(client: httpx.AsyncClient, network: Settings) -> None:
    for kind, doc in (await _served(client)).items():
        schemas = doc["components"]["schemas"]
        for name in LIVE_MAINNET_SCHEMAS:
            assert _network_values(schemas[name]) == ["kaspa:testnet-10"], (kind, name)
        assert "Kaspa Testnet-10" in doc["info"]["description"]
        assert schemas["ChannelOffer"]["properties"]["network"]["const"] == "kaspa:testnet-10"


@pytest.mark.parametrize(
    ("network", "site", "address", "tx"),
    [
        (
            "kaspa:mainnet",
            "https://kasgate.app",
            MAINNET_ADDRESS,
            MAINNET_TX,
        ),
        (
            "kaspa:testnet-10",
            "https://testnet.kasgate.app",
            TESTNET_ADDRESS,
            TESTNET_TX,
        ),
    ],
    indirect=["network"],
)
async def test_proxy_query_examples_are_network_aware(
    client: httpx.AsyncClient, network: Settings, site: str, address: str, tx: str
) -> None:
    for kind, doc in (await _served(client)).items():
        params = {k: v for k, v in doc["components"]["parameters"].items() if k.startswith("ProxyQuery")}
        assert len(params) == 19, kind
        for name, param in params.items():
            assert "example" in param["schema"], (kind, name)
            assert "example.com" not in str(param["schema"]["example"]), (kind, name)
        example = {name: param["schema"]["example"] for name, param in params.items()}
        assert example["ProxyQueryUrl"] == site
        assert example["ProxyQueryDomain"] == site.removeprefix("https://")
        assert example["ProxyQueryAddress"] == address
        assert example["ProxyQueryTxid"] == tx
        assert example["ProxyQueryTxId"] == tx
        assert example["ProxyQueryCity"] == "Hanoi"
        description = doc["components"]["parameters"]["ProxyQueryTxId"]["description"]
        if network.kaspa_network == "kaspa:mainnet":
            assert "kcc20-decode" not in description
            assert "kaspa-tx-decode" in description
        else:
            assert "kcc20-decode on Testnet 10" in description
