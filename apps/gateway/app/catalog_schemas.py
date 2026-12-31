"""JSON Schema `input_schema` and network aware `example_url` for public listings.

Shared by GET /.well-known/x402, GET /v1/catalog, GET /v1/catalog/{slug}, GET /v1/directory (which the web app
republishes byte for byte at /directory/manifest.json) and the OpenAPI documents, so every listing describes its
query parameters the same way and links to one working sample call.

* Built in KasGate feeds get a hand written JSON Schema that mirrors the validation of their /internal/feeds route.
* Any other listing gets the merchant supplied schema when one is stored, otherwise a permissive fallback schema.
* `example_url` reuses the live verified playground defaults from app.directory_playground (network aware Kaspa
  addresses and transaction ids, self hosted sample.pdf and feed.xml), so it never points at a dead placeholder.
"""

from __future__ import annotations

import copy
from typing import Any, Final
from urllib.parse import urlencode, urlsplit

from app.config import Settings

FALLBACK_INPUT_SCHEMA: Final[dict[str, Any]] = {"type": "object", "properties": {}, "additionalProperties": True}

MAINNET_NETWORK: Final = "kaspa:mainnet"
MAINNET_SERVER: Final = "https://gw.kasgate.app"
TESTNET_SERVER: Final = "https://gw-testnet.kasgate.app"

GATEKEEPER_SLUG: Final = "gatekeeper"
GATEKEEPER_EXAMPLE_PATH: Final = "l1/network"

_URL_MAX: Final = 2048
_TXID_PATTERN: Final = "^[0-9a-fA-F]{64}$"


def _url_property(description: str) -> dict[str, Any]:
    return {"type": "string", "format": "uri", "minLength": 1, "maxLength": _URL_MAX, "description": description}


def _domain_property() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 1,
        "maxLength": 253,
        "description": "Domain name to look up, for example kasgate.app. A full https URL is also accepted.",
    }


def _address_property() -> dict[str, Any]:
    return {
        "type": "string",
        "minLength": 10,
        "maxLength": 128,
        "description": "Kaspa address on this deployment's network (kaspa: on Mainnet, kaspatest: on Testnet 10).",
    }


def _txid_property() -> dict[str, Any]:
    return {
        "type": "string",
        "pattern": _TXID_PATTERN,
        "description": "Kaspa transaction id: 64 hexadecimal characters.",
    }


def _schema(properties: dict[str, dict[str, Any]], required: list[str] | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": True}
    if required:
        schema["required"] = list(required)
    return schema


BUILTIN_INPUT_SCHEMAS: Final[dict[str, dict[str, Any]]] = {
    "kas-price": _schema({}),
    "kaspa-network": _schema({}),
    "gatekeeper": _schema({}),
    "crypto-prices": _schema(
        {
            "symbols": {
                "type": "string",
                "maxLength": 300,
                "description": (
                    "Comma separated ticker symbols, for example KAS,BTC,ETH. Defaults to the standard basket."
                ),
                "example": "KAS,BTC,ETH",
            }
        }
    ),
    "weather": _schema(
        {
            "city": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "description": "City name. Give either city or both lat and lon.",
            },
            "lat": {"type": "number", "minimum": -90, "maximum": 90, "description": "Latitude in decimal degrees."},
            "lon": {"type": "number", "minimum": -180, "maximum": 180, "description": "Longitude in decimal degrees."},
        }
    ),
    "dns-whois": _schema({"domain": _domain_property()}, ["domain"]),
    "domain-security": _schema(
        {
            "domain": _domain_property(),
            "dkim_selector": {
                "type": "string",
                "maxLength": 63,
                "description": "Optional DKIM selector to check in addition to the common selectors.",
            },
        },
        ["domain"],
    ),
    "url-to-markdown": _schema({"url": _url_property("Public https URL of the page to convert to Markdown.")}, ["url"]),
    "url-screenshot": _schema(
        {
            "url": _url_property("Public https URL of the page to capture."),
            "format": {"type": "string", "enum": ["png", "pdf"], "default": "png", "description": "Output format."},
            "width": {
                "type": "integer",
                "minimum": 320,
                "maximum": 1920,
                "default": 1280,
                "description": "Viewport width in pixels.",
            },
            "height": {
                "type": "integer",
                "minimum": 240,
                "maximum": 1920,
                "default": 800,
                "description": "Viewport height in pixels.",
            },
            "full_page": {"type": "boolean", "default": False, "description": "Capture the full scrollable page."},
        },
        ["url"],
    ),
    "pdf-to-markdown": _schema(
        {
            "url": _url_property("Public https URL of the PDF to convert to Markdown."),
            "max_pages": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "default": 25,
                "description": "Maximum number of pages to convert.",
            },
        },
        ["url"],
    ),
    "rss-to-json": _schema(
        {
            "url": _url_property("Public https URL of the RSS or Atom feed."),
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "default": 20,
                "description": "Maximum number of feed items to return.",
            },
        },
        ["url"],
    ),
    "web-metadata": _schema(
        {
            "url": _url_property("Public https URL of the site to inspect."),
            "include_sitemap": {
                "type": "boolean",
                "default": True,
                "description": "Also read the site's sitemap when one is published.",
            },
            "max_sitemap_urls": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200,
                "default": 50,
                "description": "Maximum number of sitemap URLs to return.",
            },
        },
        ["url"],
    ),
    "kaspa-address": _schema({"address": _address_property()}, ["address"]),
    "kaspa-utxos": _schema(
        {
            "address": _address_property(),
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 500,
                "default": 100,
                "description": "Maximum number of UTXOs to return.",
            },
            "min_confirmations": {
                "type": "integer",
                "minimum": 0,
                "maximum": 100000,
                "default": 0,
                "description": "Only return UTXOs with at least this many confirmations.",
            },
        },
        ["address"],
    ),
    "kaspa-address-txs": _schema(
        {
            "address": _address_property(),
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "default": 10,
                "description": "Maximum number of transactions to return, newest first.",
            },
            "offset": {
                "type": "integer",
                "minimum": 0,
                "maximum": 10000,
                "default": 0,
                "description": "Number of transactions to skip. Use next_offset from the previous page.",
            },
        },
        ["address"],
    ),
    "kaspa-address-tx-count": _schema({"address": _address_property()}, ["address"]),
    "kaspa-tx": _schema({"txid": _txid_property()}, ["txid"]),
    "kaspa-tx-decode": _schema({"tx_id": _txid_property()}, ["tx_id"]),
    "kcc20-decode": _schema({"tx_id": _txid_property()}, ["tx_id"]),
}

BUILTIN_SLUGS: Final[frozenset[str]] = frozenset(BUILTIN_INPUT_SCHEMAS)


def public_gateway_base_url(settings: Settings) -> str:
    """Public https origin of this gateway: PUBLIC_BASE_URL when it is a public https origin, else the network host."""
    base = settings.public_base_url.rstrip("/")
    host = (urlsplit(base).hostname or "").lower()
    is_mainnet = settings.kaspa_network == MAINNET_NETWORK
    if (
        base.startswith("https://")
        and host not in {"localhost", "127.0.0.1", "::1"}
        and not host.endswith("dagvault.io")
    ):
        return base
    return MAINNET_SERVER if is_mainnet else TESTNET_SERVER


def builtin_input_schema(slug: str) -> dict[str, Any] | None:
    schema = BUILTIN_INPUT_SCHEMAS.get(slug)
    return copy.deepcopy(schema) if schema is not None else None


def listing_input_schema(slug: str, stored: object = None) -> dict[str, Any]:
    """Never null: the stored merchant schema, else the built in schema, else the permissive fallback."""
    if isinstance(stored, dict) and stored:
        return copy.deepcopy(stored)
    builtin = builtin_input_schema(slug)
    if builtin is not None:
        return builtin
    return copy.deepcopy(FALLBACK_INPUT_SCHEMA)


def example_query_for(slug: str, settings: Settings, demo_tx_id: str | None = None) -> dict[str, str]:
    """Live verified sample query parameters for a built in slug on this network (empty when none are needed)."""
    from app.directory_playground import demo_query_for

    query = demo_query_for(slug, settings)
    if demo_tx_id is not None and settings.kaspa_network == "kaspa:testnet-10":
        if slug == "kaspa-tx":
            query["txid"] = demo_tx_id
        elif slug in {"kaspa-tx-decode", "kcc20-decode"}:
            query["tx_id"] = demo_tx_id
    return query


def listing_example_url(slug: str, settings: Settings, stored: object = None, *, demo_tx_id: str | None = None) -> str:
    """Never null: the stored merchant example, else the public paid URL plus the verified sample parameters."""
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    base = public_gateway_base_url(settings)
    path = f"/p/{slug}"
    if slug == GATEKEEPER_SLUG:
        path = f"{path}/{GATEKEEPER_EXAMPLE_PATH}"
    query = example_query_for(slug, settings, demo_tx_id) if slug in BUILTIN_SLUGS else {}
    if query:
        return f"{base}{path}?{urlencode(query)}"
    return f"{base}{path}"


def openapi_query_parameters(slug: str, settings: Settings, demo_tx_id: str | None = None) -> list[dict[str, Any]]:
    """OpenAPI query parameter objects for one built in slug, with the network's sample value as the example."""
    schema = BUILTIN_INPUT_SCHEMAS.get(slug)
    if schema is None:
        return []
    required = set(schema.get("required", []))
    examples = example_query_for(slug, settings, demo_tx_id)
    parameters: list[dict[str, Any]] = []
    for name, prop in schema["properties"].items():
        parameter: dict[str, Any] = {
            "name": name,
            "in": "query",
            "required": name in required,
            "schema": copy.deepcopy(prop),
        }
        description = prop.get("description")
        if isinstance(description, str):
            parameter["description"] = description
        if name in examples:
            parameter["example"] = examples[name]
        elif "example" in prop:
            parameter["example"] = prop["example"]
        elif "default" in prop:
            parameter["example"] = prop["default"]
        parameters.append(parameter)
    return parameters


def builtin_endpoint_inputs(settings: Settings) -> dict[str, dict[str, Any]]:
    """Per slug input description for the OpenAPI extension x-kasgate-endpoint-inputs."""
    result: dict[str, dict[str, Any]] = {}
    for slug in sorted(BUILTIN_INPUT_SCHEMAS):
        result[slug] = {
            "input_schema": listing_input_schema(slug),
            "example_url": listing_example_url(slug, settings),
            "query_parameters": openapi_query_parameters(slug, settings),
        }
    return result
