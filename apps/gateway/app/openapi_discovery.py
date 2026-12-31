"""MPPScan / MPP OpenAPI discovery for GET /openapi.json.

Serves FastAPI's generated document enriched with the discovery extensions of
draft-payment-discovery-01 (x-service-info, per-operation x-payment-info with offers[]) plus the
price/protocols shape read by MPP registries, info.contact, and a network-aware servers list.

The paid /p/... operations are built from the same visibility predicate as GET /v1/directory
(active, publicly listed endpoints of active merchants with a payout address), so unlisted,
private, inactive or suspended endpoints never appear. Only public listing columns are read:
never upstream URLs, upstream headers, or merchant secrets.

The result is cached in memory for a short TTL. If the database is unavailable the static
document (without paid paths) is returned, so /openapi.json never fails because of the database.
app.openapi() itself is unchanged for synchronous callers.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent_listings import hidden_agent_slugs
from app.bazaar import bazaar_extension, listing_output_schema
from app.catalog_schemas import listing_example_url, listing_input_schema, openapi_query_parameters
from app.config import Settings, get_settings
from app.deps import get_sessionmaker
from app.models import Endpoint, Merchant, PriceCurrency
from app.schemas import sompi_to_kas

logger = logging.getLogger(__name__)

DISCOVERY_CACHE_TTL_SECONDS: Final = 45.0
DISCOVERY_CACHE_CONTROL: Final = "public, max-age=60"
DIRECTORY_MAX_ENTRIES: Final = 1000
GATEKEEPER_SLUG: Final = "gatekeeper"
MAINNET_NETWORK: Final = "kaspa:mainnet"
MAINNET_SERVER: Final = "https://gw.kasgate.app"
TESTNET_SERVER: Final = "https://gw-testnet.kasgate.app"
CONTACT: Final[dict[str, str]] = {
    "name": "KasGate Support",
    "email": "support@kasgate.app",
    "url": "https://kasgate.app/docs/mpp",
}
SERVICE_INFO: Final[dict[str, Any]] = {
    "categories": ["payments", "data", "developer-tools"],
    "docs": {
        "homepage": "https://kasgate.app",
        "apiReference": "https://kasgate.app/docs/mpp",
        "llms": "https://kasgate.app/llms.txt",
    },
}
GUIDANCE: Final = (
    "Paid KasGate endpoints live under /p/{slug}. Call one without payment to receive HTTP 402 with a "
    'WWW-Authenticate: Payment (method="kaspa") challenge and a PAYMENT-REQUIRED header. Pay the quoted '
    "outputs on the Kaspa network, then retry with Authorization: Payment, PAYMENT-SIGNATURE, X-K402-Payment, "
    "or a prepaid debit in X-KasGate-Prepaid. Successful paid calls return a signed receipt. "
    "GET /v1/directory lists every public paid endpoint with its current price."
)
OPENAPI_METHODS: Final = ("get", "post", "put", "patch", "delete", "head", "options")
METHODS_WITH_BODY: Final = frozenset({"post", "put", "patch"})
MERCHANT_API_KEY_SCHEME: Final = "MerchantApiKey"

GATEKEEPER_SUBPATHS: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("get", "/p/gatekeeper/l1/network", "GateKeeper Kaspa network status", "Current Kaspa L1 network status."),
    ("get", "/p/gatekeeper/l1/fees", "GateKeeper Kaspa fee estimate", "Current Kaspa L1 fee estimate."),
    (
        "get",
        "/p/gatekeeper/l1/address/{address}",
        "GateKeeper Kaspa address summary",
        "Balance and recent activity summary for a Kaspa address.",
    ),
    (
        "get",
        "/p/gatekeeper/l1/tx/{tx_id}",
        "GateKeeper Kaspa transaction summary",
        "Summary of a Kaspa transaction by transaction id.",
    ),
    ("post", "/p/gatekeeper/route", "GateKeeper payment route", "Ask GateKeeper for a payment route."),
)

PAYMENT_SECURITY: Final[list[dict[str, list[str]]]] = [
    {},
    {"MppPayment": []},
    {"PaymentSignature": []},
    {"K402Payment": []},
    {"PrepaidDebit": []},
]

PAYMENT_SCHEMES: Final[dict[str, dict[str, str]]] = {
    "MppPayment": {
        "type": "http",
        "scheme": "Payment",
        "description": (
            'MPP (method="kaspa") credential: Authorization: Payment <base64url-nopad JSON>. '
            "Send it alone, without any other payment header."
        ),
    },
    "PaymentSignature": {
        "type": "apiKey",
        "in": "header",
        "name": "PAYMENT-SIGNATURE",
        "description": "Base64(JSON) x402 payment proof for the kaspa-exact scheme.",
    },
    "K402Payment": {
        "type": "apiKey",
        "in": "header",
        "name": "X-K402-Payment",
        "description": "'kaspa-utxo <txid> <payment_id>': an already broadcast L1 payment for a k402 offer.",
    },
    "PrepaidDebit": {
        "type": "apiKey",
        "in": "header",
        "name": "X-KasGate-Prepaid",
        "description": "Base64(JSON) buyer-signed debit against a prepaid balance.",
    },
}


@dataclass(frozen=True)
class ListedEndpoint:
    """Public listing fields of one directory endpoint."""

    slug: str
    name: str
    description: str | None
    allowed_methods: tuple[str, ...]
    price_currency: str
    price_sompi: int | None
    prepaid_only: bool
    pricing_mode: str
    listing_type: str = "api"
    agent: dict[str, Any] | None = None
    chargeable: bool = True


@dataclass
class _CacheEntry:
    key: tuple[str, str]
    expires_at: float
    document: dict[str, Any]


_cache: _CacheEntry | None = None


def clear_discovery_cache() -> None:
    """Drop the cached discovery document (used by tests and after configuration changes)."""
    global _cache
    _cache = None


def discovery_server(settings: Settings) -> dict[str, str]:
    """The public server entry for this deployment: PUBLIC_BASE_URL when it is a public https origin."""
    base = settings.public_base_url.rstrip("/")
    host = (urlsplit(base).hostname or "").lower()
    is_mainnet = settings.kaspa_network == MAINNET_NETWORK
    if base.startswith("https://") and host not in {"localhost", "127.0.0.1", "::1"}:
        label = "Kaspa Mainnet" if is_mainnet else "Kaspa Testnet-10"
        return {"url": base, "description": f"KasGate Gateway ({label})"}
    if is_mainnet:
        return {"url": MAINNET_SERVER, "description": "KasGate Gateway (Kaspa Mainnet)"}
    return {"url": TESTNET_SERVER, "description": "KasGate Gateway (Kaspa Testnet-10)"}


async def load_listed_endpoints(maker: async_sessionmaker[AsyncSession]) -> list[ListedEndpoint]:
    """Active, publicly listed endpoints, using exactly the GET /v1/directory visibility predicate."""
    async with maker() as session:
        rows = (
            await session.execute(
                select(
                    Endpoint.slug,
                    Endpoint.name,
                    Endpoint.description,
                    Endpoint.allowed_methods,
                    Endpoint.price_currency,
                    Endpoint.price_sompi,
                    Endpoint.prepaid_only,
                    Endpoint.pricing_mode,
                    Merchant.kaspa_address,
                    Endpoint.listing_type,
                    Endpoint.category,
                    Endpoint.agent_details,
                    (Endpoint.upstream_url != "").label("has_upstream"),
                )
                .join(Merchant, Merchant.id == Endpoint.merchant_id)
                .where(
                    Endpoint.is_active.is_(True),
                    Endpoint.is_public_listed.is_(True),
                    Merchant.is_active.is_(True),
                    Merchant.kaspa_address.is_not(None),
                )
                .order_by(Endpoint.created_at, Endpoint.id)
                .limit(DIRECTORY_MAX_ENTRIES)
            )
        ).all()
    listed: list[ListedEndpoint] = []
    for (
        slug,
        name,
        description,
        methods,
        currency,
        price_sompi,
        prepaid_only,
        pricing_mode,
        pay_to,
        listing_type,
        category,
        details,
        has_upstream,
    ) in rows:
        if pay_to is None:
            continue
        listed.append(
            ListedEndpoint(
                slug=slug,
                name=name,
                description=description,
                allowed_methods=tuple(methods or ()),
                price_currency=str(getattr(currency, "value", currency)),
                price_sompi=price_sompi,
                prepaid_only=bool(prepaid_only),
                pricing_mode=pricing_mode,
                listing_type=str(listing_type or "api"),
                agent=(
                    {
                        "name": name,
                        "framework": (details or {}).get("framework"),
                        "category": category,
                        "connection_type": (details or {}).get("connection_type"),
                        "logo_url": (details or {}).get("logo_url"),
                        "description": description,
                    }
                    if listing_type == "agent"
                    else None
                ),
                chargeable=listing_type != "agent" or bool(has_upstream),
            )
        )
    return listed


FAVICON_PATH: Final = Path(__file__).resolve().parent / "static" / "favicon.ico"


def _unique_protocols(protocols: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Advertise each protocol once; offers[] retains all supported payment intents."""
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for protocol in protocols:
        names = set(protocol)
        if names & seen:
            continue
        seen.update(names)
        unique.append(protocol)
    return unique


def _kas_decimal(sompi: int) -> str:
    text = sompi_to_kas(sompi)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def payment_info(endpoint: ListedEndpoint) -> dict[str, Any]:
    """x-payment-info for one paid endpoint: canonical offers[] plus registry price and protocols."""
    dynamic = endpoint.price_currency == PriceCurrency.USD.value or endpoint.price_sompi is None
    if endpoint.pricing_mode == "metered":
        dynamic = True
    amount: str | None = None if dynamic else str(endpoint.price_sompi)
    offers: list[dict[str, Any]] = []
    protocols: list[dict[str, Any]] = []
    if not endpoint.prepaid_only:
        charge: dict[str, Any] = {"intent": "charge", "method": "kaspa", "amount": amount, "currency": "KAS"}
        if dynamic:
            charge["description"] = "Price is quoted in sompi by the HTTP 402 challenge at request time."
        offers.append(charge)
        protocols.append({"mpp": {"method": "kaspa", "intent": "charge", "currency": "KAS"}})
        protocols.append({"x402": {}})
    session: dict[str, Any] = {"intent": "session", "method": "kaspa", "amount": amount, "currency": "KAS"}
    if dynamic:
        session["description"] = "Prepaid session debit; the amount is quoted by the HTTP 402 challenge."
    elif endpoint.pricing_mode == "metered":
        session["description"] = "Prepaid session debit, metered up to the listed maximum per call."
    offers.append(session)
    protocols.append({"mpp": {"method": "kaspa", "intent": "session", "currency": "KAS"}})

    price: dict[str, Any]
    # Discovery prices describe the KAS amount payable at request time.
    if dynamic or endpoint.price_sompi is None:
        price = {"mode": "dynamic", "currency": "KAS"}
    else:
        price = {"mode": "fixed", "currency": "KAS", "amount": _kas_decimal(endpoint.price_sompi)}
    result: dict[str, Any] = {"offers": offers, "price": price, "protocols": _unique_protocols(protocols)}
    if not endpoint.prepaid_only:
        settings = get_settings()
        offer: dict[str, Any] = {
            "scheme": "kaspa-exact-v1",
            "network": settings.kaspa_network,
            "asset": "KAS",
            "maxTimeoutSeconds": settings.payment_max_age_seconds,
        }
        if amount is not None:
            offer["amount"] = amount
        result["accepts"] = [offer]
    return result


def _responses(method: str) -> dict[str, Any]:
    return {
        "200": {
            "description": "Paid response relayed from the seller upstream. Adds Payment-Receipt after an "
            "Authorization: Payment credential.",
            "headers": {
                "Payment-Receipt": {
                    "description": 'MPP (method="kaspa") receipt, base64url-nopad JSON with a signed KasGate receipt.',
                    "schema": {"type": "string"},
                },
                "PAYMENT-RESPONSE": {
                    "description": "Base64 settlement response for x402 payments.",
                    "schema": {"type": "string"},
                },
            },
            "content": {"application/json": {"schema": {}}},
        },
        "402": {
            "description": 'Payment Required. Carries WWW-Authenticate: Payment (method="kaspa") challenges and '
            "the PAYMENT-REQUIRED header with the payment offers.",
            "headers": {
                "WWW-Authenticate": {
                    "description": 'MPP Payment challenge: Payment id="...", realm="...", method="kaspa", '
                    'intent="charge" or intent="session", expires="...", request="...".',
                    "schema": {"type": "string"},
                },
                "PAYMENT-REQUIRED": {
                    "description": "Base64 canonical JSON payment offer envelope.",
                    "schema": {"type": "string"},
                },
            },
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "description": "Error body that also lists every way to pay in accepts[].",
                        "additionalProperties": True,
                    }
                }
            },
        },
    }


def _path_parameters(path: str) -> list[dict[str, Any]]:
    return [
        {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
        for name in re.findall(r"\{([^{}]+)\}", path)
    ]


def paid_operation(
    method: str,
    path: str,
    endpoint: ListedEndpoint,
    summary: str,
    description: str | None,
    *,
    demo_tx_id: str | None = None,
) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "tags": ["paid"],
        "operationId": "paid_" + method + "_" + re.sub(r"[^a-zA-Z0-9]+", "_", path).strip("_"),
        "summary": summary,
        "security": copy.deepcopy(PAYMENT_SECURITY),
        "x-payment-info": payment_info(endpoint),
        "responses": _responses(method),
    }
    if description:
        operation["description"] = description
    params = _path_parameters(path)
    query = openapi_query_parameters(endpoint.slug, get_settings(), demo_tx_id) if method in {"get", "head"} else []
    input_schema = listing_input_schema(endpoint.slug)
    output_schema = listing_output_schema(
        endpoint.slug,
        endpoint.name,
        description if path != f"/p/{endpoint.slug}" else endpoint.description,
        subpath=path != f"/p/{endpoint.slug}",
    )
    bazaar = bazaar_extension(
        slug=endpoint.slug,
        method=method,
        input_schema=input_schema,
        output_schema=output_schema,
        path=path,
    )
    operation["x-bazaar"] = bazaar
    if not query:
        input_properties = bazaar["schema"]["properties"]["input"]["properties"]
        query_schema = input_properties.get("queryParams", {})
        query_props = query_schema.get("properties", {})
        if isinstance(query_props, dict):
            required = query_schema.get("required", [])
            for name, prop in query_props.items():
                query.append(
                    {
                        "name": name,
                        "in": "query",
                        "required": name in required,
                        "schema": copy.deepcopy(prop),
                    }
                )
    if params or query:
        operation["parameters"] = [*params, *query]
    operation["x-kasgate-input-schema"] = input_schema
    operation["x-kasgate-example-url"] = listing_example_url(endpoint.slug, get_settings(), demo_tx_id=demo_tx_id)
    operation["responses"]["200"]["content"]["application/json"]["schema"] = output_schema
    if endpoint.listing_type == "agent":
        operation["x-kasgate-listing-type"] = "agent"
        operation["x-kasgate-agent"] = endpoint.agent
        operation["x-kasgate-chargeable"] = endpoint.chargeable
    if method in METHODS_WITH_BODY:
        body_schema = bazaar["schema"]["properties"]["input"]["properties"].get(
            "body", {"type": "object", "additionalProperties": True}
        )
        operation["requestBody"] = {
            "required": False,
            "description": "Forwarded to the seller upstream.",
            "content": {"application/json": {"schema": copy.deepcopy(body_schema)}},
        }
    return operation


def build_paid_paths(listed: list[ListedEndpoint], demo_tx_id: str | None = None) -> dict[str, dict[str, Any]]:
    paths: dict[str, dict[str, Any]] = {}
    gatekeeper: ListedEndpoint | None = None
    for endpoint in listed:
        if endpoint.listing_type == "agent" and not endpoint.chargeable:
            continue
        path = f"/p/{endpoint.slug}"
        methods = [m.lower() for m in endpoint.allowed_methods if m.lower() in OPENAPI_METHODS]
        if not methods:
            methods = ["get"]
        item: dict[str, Any] = {}
        for method in dict.fromkeys(methods):
            item[method] = paid_operation(
                method,
                path,
                endpoint,
                summary=f"{endpoint.name} (paid)",
                description=endpoint.description,
                demo_tx_id=demo_tx_id,
            )
        paths[path] = item
        if endpoint.slug == GATEKEEPER_SLUG:
            gatekeeper = endpoint
    if gatekeeper is not None:
        allowed = {m.lower() for m in gatekeeper.allowed_methods}
        for method, path, summary, description in GATEKEEPER_SUBPATHS:
            if allowed and method not in allowed:
                continue
            paths.setdefault(path, {})[method] = paid_operation(method, path, gatekeeper, summary, description)
    return paths


def _declare_auth_modes(document: dict[str, Any]) -> None:
    """Give every management operation an explicit auth mode for discovery registries.

    Operations that reference the merchant bearer scheme also reference an equivalent apiKey scheme
    (registries classify bearer schemes as undeclared). Operations without any security declaration
    get security: [] to state that they need no API key.
    """
    components = document.setdefault("components", {})
    schemes = components.setdefault("securitySchemes", {})
    bearer = schemes.get("HTTPBearer")
    if isinstance(bearer, dict):
        schemes.setdefault(
            MERCHANT_API_KEY_SCHEME,
            {
                "type": "apiKey",
                "in": "header",
                "name": "Authorization",
                "description": "Same credential as HTTPBearer: 'Bearer <merchant API key or dashboard session>'.",
            },
        )
    for item in document.get("paths", {}).values():
        if not isinstance(item, dict):
            continue
        for method, operation in item.items():
            if method not in OPENAPI_METHODS or not isinstance(operation, dict):
                continue
            security = operation.get("security")
            if security is None or security == []:
                operation["security"] = []
                continue
            if MERCHANT_API_KEY_SCHEME not in schemes:
                continue
            names = {name for requirement in security if isinstance(requirement, dict) for name in requirement}
            if "HTTPBearer" in names and MERCHANT_API_KEY_SCHEME not in names:
                operation["security"] = [*security, {MERCHANT_API_KEY_SCHEME: []}]


def _lift_embedded_definitions(document: dict[str, Any]) -> None:
    """Move Pydantic definitions embedded in manual request or response bodies into OpenAPI components.

    JSON Pointer references are resolved from the root of the whole document, never from the nested schema.
    """

    def lift(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                lift(item)
            return
        if not isinstance(node, dict):
            return
        definitions = node.pop("$defs", None)
        if isinstance(definitions, dict) and definitions:
            schemas = document.setdefault("components", {}).setdefault("schemas", {})
            mapping: dict[str, str] = {}

            def rewrite(value: Any) -> Any:
                if isinstance(value, list):
                    return [rewrite(item) for item in value]
                if not isinstance(value, dict):
                    return value
                result: dict[str, Any] = {}
                for key, item in value.items():
                    if key == "$ref" and isinstance(item, str) and item.startswith("#/$defs/"):
                        old, sep, rest = item[len("#/$defs/") :].partition("/")
                        if old in mapping:
                            pointer = mapping[old].replace("~", "~0").replace("/", "~1")
                            result[key] = "#/components/schemas/" + pointer + (sep + rest if sep else "")
                            continue
                    result[key] = rewrite(item)
                return result

            # Start with the original names; choose alternatives only when a different component already uses one.
            for name in definitions:
                mapping[name] = name
            rewritten = {name: rewrite(value) for name, value in definitions.items()}
            reserved = set(schemas) | set(definitions)
            for name, value in rewritten.items():
                if name in schemas and schemas[name] != value:
                    index = 2
                    candidate = f"{name}_{index}"
                    while candidate in reserved:
                        index += 1
                        candidate = f"{name}_{index}"
                    mapping[name] = candidate
                    reserved.add(candidate)
            rewritten = {name: rewrite(value) for name, value in definitions.items()}
            for name, value in rewritten.items():
                schemas[mapping[name]] = value
            replaced = rewrite({key: value for key, value in node.items()})
            node.clear()
            node.update(replaced)
        elif definitions is not None:
            node["$defs"] = definitions
        for value in list(node.values()):
            lift(value)

    lift(document)


def enrich_document(
    base: dict[str, Any],
    settings: Settings,
    listed: list[ListedEndpoint] | None,
    demo_tx_id: str | None = None,
) -> dict[str, Any]:
    document = copy.deepcopy(base)
    info = document.setdefault("info", {})
    info["contact"] = dict(CONTACT)
    info.setdefault("x-guidance", GUIDANCE)
    document["servers"] = [discovery_server(settings)]
    document["x-service-info"] = copy.deepcopy(SERVICE_INFO)
    _declare_auth_modes(document)
    if listed:
        schemes = document.setdefault("components", {}).setdefault("securitySchemes", {})
        for name, scheme in PAYMENT_SCHEMES.items():
            schemes.setdefault(name, dict(scheme))
        paths = document.setdefault("paths", {})
        for path, item in build_paid_paths(listed, demo_tx_id).items():
            paths.setdefault(path, item)
        profiles = [
            {
                "slug": endpoint.slug,
                "name": endpoint.name,
                "description": endpoint.description,
                "listing_type": "agent",
                "agent": endpoint.agent,
                "chargeable": False,
            }
            for endpoint in listed
            if endpoint.listing_type == "agent" and not endpoint.chargeable
        ]
        if profiles:
            document["x-kasgate-agent-profiles"] = profiles
    _lift_embedded_definitions(document)
    return document


async def discovery_document(app: FastAPI) -> dict[str, Any]:
    global _cache
    settings = get_settings()
    key = (settings.kaspa_network, settings.public_base_url)
    now = time.monotonic()
    if _cache is not None and _cache.key == key and _cache.expires_at > now:
        agent_slugs: set[str] = set()
        for path, item in _cache.document.get("paths", {}).items():
            if isinstance(item, dict):
                for operation in item.values():
                    if isinstance(operation, dict) and operation.get("x-kasgate-listing-type") == "agent":
                        parts = path.split("/")
                        if len(parts) > 2 and parts[1] == "p":
                            agent_slugs.add(parts[2])
        for profile in _cache.document.get("x-kasgate-agent-profiles", []):
            agent_slugs.add(str(profile["slug"]))
        if not agent_slugs:
            return _cache.document
        try:
            cached_maker: async_sessionmaker[AsyncSession] = app.dependency_overrides.get(
                get_sessionmaker, get_sessionmaker
            )()
            async with cached_maker() as session:
                hidden = await hidden_agent_slugs(session, agent_slugs)
        except Exception:
            logger.warning("openapi discovery: database unavailable, serving static document", exc_info=True)
            return enrich_document(app.openapi(), settings, None)
        if not hidden:
            return _cache.document
    base = app.openapi()
    listed: list[ListedEndpoint] | None
    try:
        maker: async_sessionmaker[AsyncSession] = app.dependency_overrides.get(get_sessionmaker, get_sessionmaker)()
        listed = await load_listed_endpoints(maker)
    except Exception:
        logger.warning("openapi discovery: database unavailable, serving static document", exc_info=True)
        return enrich_document(base, settings, None)
    demo_tx_id: str | None = None
    if listed and settings.kaspa_network == "kaspa:testnet-10":
        from app.directory_playground import listing_demo_tx, needs_listing_demo_tx

        if needs_listing_demo_tx((endpoint.slug for endpoint in listed), settings):
            import httpx

            http_client = getattr(app.state, "http_client", None)
            if isinstance(http_client, httpx.AsyncClient):
                demo_tx_id = await listing_demo_tx(settings, http_client)
    document = enrich_document(base, settings, listed, demo_tx_id)
    _cache = _CacheEntry(key=key, expires_at=now + DISCOVERY_CACHE_TTL_SECONDS, document=document)
    return document


def install_discovery_routes(app: FastAPI) -> None:
    """Replace FastAPI's GET /openapi.json with the enriched discovery document."""
    app.router.routes = [route for route in app.router.routes if getattr(route, "path", None) != app.openapi_url]

    @app.get("/openapi.json", include_in_schema=False)
    async def openapi_discovery(request: Request) -> Response:
        document = await discovery_document(request.app)
        response = JSONResponse(content=document, headers={"Cache-Control": DISCOVERY_CACHE_CONTROL})
        if b'"x-kasgate-listing-type":"agent"' in response.body or document.get("x-kasgate-agent-profiles"):
            response.headers["Cache-Control"] = "no-store"
        return response

    favicon_bytes = FAVICON_PATH.read_bytes()

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
    async def favicon(request: Request) -> Response:
        return Response(
            content=b"" if request.method == "HEAD" else favicon_bytes,
            media_type="image/x-icon",
            headers={
                "Cache-Control": "public, max-age=86400",
                "Content-Length": str(len(favicon_bytes)),
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/.well-known/402index-verify.txt", include_in_schema=False)
    async def index402_verify() -> Response:
        value = index402_verify_value(get_settings().index402_verify_hash)
        if value is None:
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        return Response(
            content=value,
            media_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )


INDEX402_VERIFY_MAX_BYTES: Final = 1024


def index402_verify_value(raw: str) -> str | None:
    """The trimmed verification hash, or None when unset, oversized, or containing control characters."""
    value = raw.strip()
    if not value:
        return None
    if len(value.encode("utf-8")) > INDEX402_VERIFY_MAX_BYTES:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    return value
