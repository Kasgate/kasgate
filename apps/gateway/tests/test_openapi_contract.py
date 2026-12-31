"""OpenAPI 3.1 contract (KCOS-16): docs/openapi/kasgate-402.v1.yaml against the live gateway.

Checks the document's structure, its codegen hygiene, the HTTP 402 / Private 402 / receipt coverage, that every
documented route really exists on create_app() with the same path parameter names and methods, and that
GET /v1/openapi.json and GET /v1/openapi.yaml serve the canonical file.
"""

import re
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi import FastAPI
from starlette.routing import Match

from app import openapi_spec
from app.main import create_app
from app.pay_ops import CSV_COLUMNS
from app.private402 import HEADER_ENCRYPTED, HEADER_PRIVATE_INDEX, HEADER_REQUEST_TARGET
from app.proxy import PROXIED_METHODS
from app.proxy import router as proxy_router
from app.receipts import RECEIPT_SCHEME, ChannelReceiptFields, ReceiptFields
from app.schemas import (
    HEADER_CHANNEL_VOUCHER,
    HEADER_K402_PAYMENT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_DEBIT,
    HEADER_PREPAID_RECEIPT,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
    HEADER_TRIAL_CALL,
    HEADER_TRIAL_OFFER,
)

GATEWAY_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = GATEWAY_DIR.parent.parent
CANONICAL = REPO_DIR / "docs" / "openapi" / "kasgate-402.v1.yaml"
STATIC_COPY = GATEWAY_DIR / "app" / "static" / "kasgate-402.v1.yaml"
SERVER_URL = "https://gw-testnet.kasgate.app"
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
COMPONENT_SECTIONS = ("schemas", "responses", "parameters", "headers", "securitySchemes", "requestBodies")
# Operations the spec documents from the live OpenAPI output; each prefix must be covered in both directions.
LIVE_PREFIXES = (
    "/v1/prepaid",
    "/v1/trials",
    "/v1/channels",
    "/v1/merchant/channels",
    "/v1/pay",
    "/v1/pos",
    "/v1/receipts",
    "/v1/catalog",
    "/v1/quote",
    "/v1/directory",
    "/.well-known/x402",
)


@pytest.fixture(scope="module")
def spec_text() -> str:
    return CANONICAL.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def spec(spec_text: str) -> dict[str, Any]:
    document = yaml.safe_load(spec_text)
    assert isinstance(document, dict)
    return document


@pytest.fixture(scope="module")
def gateway() -> FastAPI:
    return create_app()


def operations(spec: dict[str, Any]) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (path, method, op)
        for path, item in spec["paths"].items()
        for method, op in item.items()
        if method in HTTP_METHODS
    ]


def resolve(spec: dict[str, Any], node: Any) -> Any:
    """Follow a local $ref chain to the object it names."""
    seen: set[str] = set()
    while isinstance(node, dict) and "$ref" in node:
        pointer = node["$ref"]
        assert isinstance(pointer, str) and pointer.startswith("#/"), pointer
        assert pointer not in seen, f"circular $ref {pointer}"
        seen.add(pointer)
        target: Any = spec
        for part in pointer[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            assert isinstance(target, dict) and part in target, f"dangling $ref {pointer}"
            target = target[part]
        node = target
    return node


def walk(node: Any, path: str = "#") -> Any:
    yield path, node
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, f"{path}[{index}]")


def sample_path(template: str) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: "a/b" if m.group(1) == "path" else "sample", template)


def route_matches(app: FastAPI, method: str, path: str) -> bool:
    scope = {
        "type": "http",
        "method": method.upper(),
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }
    return any(route.matches(scope)[0] == Match.FULL for route in app.router.routes)


# ---------------------------------------------------------------- canonical file and Docker build context


def test_static_copy_is_byte_identical_to_canonical() -> None:
    """The image is built from apps/gateway, which cannot read ../../docs: the shipped copy must never drift."""
    assert STATIC_COPY.is_file()
    assert STATIC_COPY.read_bytes() == CANONICAL.read_bytes()


def test_pay_csv_export_documents_refund_columns(spec: dict[str, Any]) -> None:
    operation = spec["paths"]["/v1/pay/export.csv"]["get"]
    response = operation["responses"]["200"]
    description: str = response["description"]
    first = description.removeprefix("CSV columns: ").split(" ", 1)[0]
    rest = description.split("The remaining columns follow in this order: ", 1)[1].split(" ", 1)[0].removesuffix(".")
    assert [*first.split(","), *rest.split(",")] == list(CSV_COLUMNS)
    assert "The limit is 10000 orders" in operation["description"]
    assert "Date filters use the order creation date" in operation["description"]


async def test_served_openapi_documents_refund_fields(gateway: FastAPI) -> None:
    assert STATIC_COPY.read_bytes() == CANONICAL.read_bytes()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://gateway.test") as client:
        response = await client.get("/v1/openapi.json")
        yaml_response = await client.get("/v1/openapi.yaml")
    assert response.status_code == yaml_response.status_code == 200
    served: dict[str, Any] = response.json()
    assert yaml.safe_load(yaml_response.content) == served

    receipt = resolve(served, served["paths"]["/v1/pay/receipts/{session_id}"]["get"]["responses"]["200"])
    receipt_schema = receipt["content"]["application/json"]["schema"]
    props = receipt_schema["properties"]
    assert props["refund_status"]["enum"] == ["none", "partial", "full"]
    item = resolve(served, props["refunds"]["items"])
    expected = ["refund_id", "status", "asset", "chain", "amount_base_units", "txid", "completed_at"]
    assert set(item["properties"]) == set(expected)
    assert item["required"] == expected
    assert item["properties"]["status"]["enum"] == ["completed"]
    assert item["properties"]["asset"]["enum"] == ["KAS", "USDC", "USDT"]
    assert item["properties"]["chain"]["enum"] == ["kaspa", "base", "bnb"]

    live = gateway.openapi()
    live_receipt = live["paths"]["/v1/pay/receipts/{session_id}"]["get"]["responses"]["200"]
    assert live_receipt["content"]["application/json"]["schema"]["properties"] == props

    for path in ("/v1/pay/orders/{session_id}", "/v1/pay/orders/{session_id}/refunds"):
        operation = served["paths"][path]["get"]
        body = resolve(served, operation["responses"]["200"])["content"]["application/json"]["schema"]
        refund = resolve(served, resolve(served, body)["properties"]["refunds"]["items"])
        for field, decimals in (("refund_kas_usd_rate", 8), ("refund_usd_value", 2)):
            schema = refund["properties"][field]
            assert schema["type"] == ["string", "null"]
            assert f"{decimals} decimals" in schema["description"]
            assert "null" in schema["description"].lower()
        for document_op in (operation, live["paths"][path]["get"]):
            assert "refund_kas_usd_rate" in document_op["description"]
            assert "refund_usd_value" in document_op["description"]

    for method in ("get", "patch"):
        operation = served["paths"]["/v1/merchants/me"][method]
        body = resolve(served, operation["responses"]["200"])["content"]["application/json"]["schema"]
        setting = resolve(served, body)["properties"]["refund_basis_default"]
        assert setting["enum"] == ["usd_value", "kas_amount"]
        assert setting["default"] == "kas_amount"
        unauthorized = operation["responses"]["401"]["content"]["application/json"]["schema"]
        assert unauthorized == {"$ref": "#/components/schemas/MerchantUnauthorizedError"}
        assert "refund_basis_default" in live["paths"]["/v1/merchants/me"][method]["description"]
    patch = served["paths"]["/v1/merchants/me"]["patch"]
    update = resolve(served, patch["requestBody"]["content"]["application/json"]["schema"])
    assert update["properties"]["refund_basis_default"]["enum"] == ["usd_value", "kas_amount"]
    assert "kas_amount" in update["properties"]["refund_basis_default"]["description"]
    components = live["components"]["schemas"]
    read_setting = components["MerchantRead"]["properties"]["refund_basis_default"]
    assert read_setting["enum"] == ["usd_value", "kas_amount"] and read_setting["default"] == "kas_amount"
    write_setting = components["MerchantUpdate"]["properties"]["refund_basis_default"]
    assert "kas_amount" in write_setting["description"]
    assert any(variant.get("enum") == ["usd_value", "kas_amount"] for variant in write_setting["anyOf"])

    confirm_path = "/v1/pay/orders/{session_id}/refunds/{refund_id}/confirm"
    for document in (served, live):
        description = document["paths"][confirm_path]["post"]["description"]
        assert "own wallet" in description
        assert "read only checks" in description
        assert "USDC and USDT" in description
        assert "sandbox only" in description

    export = served["paths"]["/v1/pay/export.csv"]["get"]["responses"]["200"]["description"]
    first = export.removeprefix("CSV columns: ").split(" ", 1)[0]
    rest = export.split("The remaining columns follow in this order: ", 1)[1].split(" ", 1)[0].removesuffix(".")
    columns = [*first.split(","), *rest.split(",")]
    assert columns[44:46] == ["refund_kas_usd_rate", "refund_usd_value"]
    assert columns == list(CSV_COLUMNS)


def test_dockerfile_ships_the_static_copy() -> None:
    dockerfile = (GATEWAY_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY . ." in dockerfile  # the whole of apps/gateway, including app/static, is in the image
    assert openapi_spec.SPEC_PATH == STATIC_COPY


# ---------------------------------------------------------------- OpenAPI 3.1 structure


def test_top_level_structure(spec: dict[str, Any], spec_text: str) -> None:
    assert spec["openapi"] == "3.1.0"
    for key in ("info", "servers", "paths", "components"):
        assert spec.get(key), key
    assert spec["info"]["title"] and spec["info"]["version"]
    assert [server["url"] for server in spec["servers"]] == [SERVER_URL]
    assert "testnet-10" in spec["servers"][0]["description"].lower()
    # Only refund confirmation describes both networks, because Mainnet stablecoin refunds are verified on chain.
    confirm = spec["paths"]["/v1/pay/orders/{session_id}/refunds/{refund_id}/confirm"]["post"]
    fields = spec["components"]["schemas"]["PayRefundConfirmRequest"]["properties"]
    allowed = [
        confirm["description"],
        fields["tx_hash"]["description"],
        fields["sandbox_simulate"]["description"],
    ]
    lines = [line for line in spec_text.splitlines() if "mainnet" in line.lower()]
    assert len(lines) == len(allowed)
    for line in lines:
        assert any(description in line.replace("''", "'") for description in allowed), line
    for section in ("schemas", "securitySchemes", "headers", "parameters", "responses"):
        assert spec["components"][section], section
    for name in spec["components"]["schemas"]:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+", name), name


def test_every_ref_resolves(spec: dict[str, Any]) -> None:
    refs = [node["$ref"] for _, node in walk(spec) if isinstance(node, dict) and "$ref" in node]
    assert len(refs) > 100
    for pointer in refs:
        assert resolve(spec, {"$ref": pointer}) is not None, pointer


def test_discriminator_mappings_resolve(spec: dict[str, Any]) -> None:
    for path, node in walk(spec):
        if isinstance(node, dict) and "discriminator" in node:
            assert "oneOf" in node, path
            for target in node["discriminator"].get("mapping", {}).values():
                resolve(spec, {"$ref": target})


def test_codegen_hygiene(spec: dict[str, Any]) -> None:
    """No anyOf; oneOf only as a discriminated union or a nullable $ref; nullable enums and required lists are sound."""
    for path, node in walk(spec["components"]):
        if not isinstance(node, dict):
            continue
        assert "anyOf" not in node, path
        if "oneOf" in node:
            variants = node["oneOf"]
            nullable_pair = len(variants) == 2 and {"type": "null"} in variants
            assert "discriminator" in node or nullable_pair, f"ambiguous oneOf at {path}"
        if "enum" in node and None in node["enum"]:
            assert "null" in node["type"], path
        if isinstance(node.get("properties"), dict) and "required" in node and "allOf" not in node:
            assert set(node["required"]) <= set(node["properties"]), path
    for path, node in walk(spec["paths"]):
        assert not (isinstance(node, dict) and "anyOf" in node), path


def test_operations_are_complete_and_unique(spec: dict[str, Any]) -> None:
    ops = operations(spec)
    assert len(ops) >= 50
    ids = [op.get("operationId") for _, _, op in ops]
    assert all(isinstance(i, str) and re.fullmatch(r"[a-z][A-Za-z0-9]*", i) for i in ids), ids
    assert len(set(ids)) == len(ids), sorted(i for i in ids if ids.count(i) > 1)
    schemes = spec["components"]["securitySchemes"]
    tags = {tag["name"] for tag in spec["tags"]}
    for path, method, op in ops:
        where = f"{method.upper()} {path}"
        assert op["tags"] and set(op["tags"]) <= tags, where
        assert op["responses"], where
        for requirement in op.get("security", []):
            assert set(requirement) <= set(schemes), where
        declared = {resolve(spec, p)["name"] for p in op.get("parameters", []) if resolve(spec, p)["in"] == "path"}
        assert declared == set(re.findall(r"\{(\w+)\}", path)), where
        success = [code for code in op["responses"] if re.fullmatch(r"2\d\d", code)]
        assert success, where
        for code, response in op["responses"].items():
            assert isinstance(code, str) and re.fullmatch(r"[1-5]\d\d", code), where
            body = resolve(spec, response)
            assert body.get("description"), f"{where} {code}"
            for media in body.get("content", {}).values():
                assert media.get("schema"), f"{where} {code}: untyped response body"
        for code in success:
            body = resolve(spec, op["responses"][code])
            assert body.get("content") or method == "head", f"{where} {code}: typed body expected"


# ---------------------------------------------------------------- HTTP 402 proxy lifecycle


def test_proxy_paths_and_methods_match_the_gateway(spec: dict[str, Any]) -> None:
    documented = {path: {m.upper() for m in item} for path, item in spec["paths"].items() if path.startswith("/p/")}
    live = {route.path_format: set(route.methods) for route in proxy_router.routes if hasattr(route, "methods")}  # type: ignore[attr-defined]
    assert documented == {"/p/{slug}": set(PROXIED_METHODS), "/p/{slug}/{path}": set(PROXIED_METHODS)}
    assert documented == live


def test_payment_headers_are_declared_as_security_schemes(spec: dict[str, Any]) -> None:
    schemes = spec["components"]["securitySchemes"]
    headers = {s["name"]: key for key, s in schemes.items() if s["type"] == "apiKey" and s["in"] == "header"}
    for name in (
        HEADER_PAYMENT_SIGNATURE,  # carries the L1 txId (kaspa-exact-v1 / kaspa-exact-v2)
        HEADER_K402_PAYMENT,  # 'kaspa-utxo <txid> <payment_id>'
        HEADER_PREPAID_DEBIT,
        HEADER_TRIAL_CALL,
        HEADER_CHANNEL_VOUCHER,
    ):
        assert name in headers, name
    assert schemes["MerchantBearer"]["type"] == "http" and schemes["MerchantBearer"]["scheme"] == "bearer"
    for path in ("/p/{slug}", "/p/{slug}/{path}"):
        for op in spec["paths"][path].values():
            alternatives = {key for requirement in op["security"] for key in requirement}
            assert alternatives == set(headers.values())
            assert {} in op["security"]  # unpaid calls are allowed: they answer 402
            assert all(len(requirement) <= 1 for requirement in op["security"])  # never combined
    assert spec["paths"]["/v1/prepaid/deposits"]["post"]["security"] == [{"PaymentSignature": []}]


def test_402_response_carries_the_challenge_headers(spec: dict[str, Any]) -> None:
    for path in ("/p/{slug}", "/p/{slug}/{path}"):
        for op in spec["paths"][path].values():
            response = resolve(spec, op["responses"]["402"])
            assert HEADER_PAYMENT_REQUIRED in response["headers"]
            assert HEADER_TRIAL_OFFER in response["headers"]
            assert response["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/X402ErrorBody"}
            success = resolve(spec, op["responses"]["200"])
            for name in (
                HEADER_PAYMENT_RESPONSE,
                HEADER_PREPAID_RECEIPT,
                HEADER_RESPONSE_HASH,
                HEADER_RECEIPT,
            ):
                assert name in success["headers"], name
    schemas = spec["components"]["schemas"]
    envelope = schemas["PaymentRequiredEnvelope"]
    assert {"x402Version", "resource", "accepts", "nonce", "expiresAt"} <= set(envelope["properties"])
    assert schemas["PaymentSignature"]["properties"]["txId"]
    assert {"kaspa-exact-v1", "kaspa-utxo", "exact", "kasgate-prepaid-v1", "kasgate-channel-v1"} == set(
        schemas["X402ErrorBody"]["properties"]["accepts"]["items"]["discriminator"]["mapping"]
    )
    assert "channel_payment_rejected" in schemas["X402ErrorBody"]["properties"]["error"]["enum"]


def test_private_402_headers(spec: dict[str, Any]) -> None:
    parameters = spec["components"]["parameters"]
    encrypted = parameters["PrivateEncrypted"]
    assert (encrypted["name"], encrypted["in"], encrypted["schema"]["enum"]) == (HEADER_ENCRYPTED, "header", ["1"])
    headers = spec["components"]["headers"]
    assert "request_sha256" in headers["UpstreamRequestTarget"]["description"]
    assert "HD index" in headers["UpstreamPrivateIndex"]["description"]
    for path in ("/p/{slug}", "/p/{slug}/{path}"):
        for method, op in spec["paths"][path].items():
            assert {"$ref": "#/components/parameters/PrivateEncrypted"} in op["parameters"]
            assert set(op["x-kasgate-upstream-request-headers"]) == {
                HEADER_ENCRYPTED,
                HEADER_REQUEST_TARGET,
                HEADER_PRIVATE_INDEX,
            }
            if method in ("post", "put", "patch", "delete"):
                assert "application/kasgate-encrypted+json" in op["requestBody"]["content"]
    envelope = spec["components"]["schemas"]["PrivateEnvelope"]
    assert set(envelope["required"]) == {"v", "kid", "epk", "n", "ct"}
    assert "private402" in spec["components"]["schemas"]["CatalogEndpoint"]["properties"]


# ---------------------------------------------------------------- receipts, catalog keys, ZK


def test_receipt_schema_matches_the_signed_fields(spec: dict[str, Any]) -> None:
    schemas = spec["components"]["schemas"]
    receipt = schemas["Receipt"]
    assert receipt["properties"]["scheme"]["enum"] == [RECEIPT_SCHEME] == ["kasgate-receipt-v1"]
    signed = set(ReceiptFields.model_fields) | set(ChannelReceiptFields.model_fields)
    assert set(receipt["properties"]) == signed | {"gateway_signature"}
    assert set(receipt["required"]) == set(ReceiptFields.model_fields) - {"txid", "response_bytes"} | {
        "gateway_signature"
    }
    assert receipt["additionalProperties"] is False
    assert receipt["properties"]["payment_kind"]["enum"] == ["channel", "sandbox"]
    assert re.fullmatch(receipt["properties"]["gateway_signature"]["pattern"], "0" * 128)


def test_receipt_lookup_route(spec: dict[str, Any]) -> None:
    operation = spec["paths"]["/v1/receipts/{txid}"]["get"]
    pattern = spec["components"]["schemas"]["ReceiptLookupId"]["pattern"]
    for lookup in ("a" * 64, f"prepaid:{uuid.uuid4()}", "channel:" + "b" * 64 + ":7"):
        assert re.fullmatch(pattern, lookup), lookup
    assert "prepaid:" in operation["parameters"][0]["description"]
    assert "channel:" in operation["parameters"][0]["description"]
    ok = operation["responses"]["200"]
    assert ok["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/Receipt"}
    assert set(operation["responses"]) >= {"200", "404", "503"}


@pytest.mark.parametrize("path", ["/v1/catalog", "/.well-known/x402"])
def test_catalog_publishes_receipt_keys(spec: dict[str, Any], path: str) -> None:
    schema = spec["components"]["schemas"]["CatalogPage"]
    assert spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/CatalogPage"
    }
    assert schema["properties"]["receipt_signing_pubkey"]["type"] == ["string", "null"]
    keys = schema["properties"]["receipt_signing_pubkeys"]
    assert keys["items"] == {"$ref": "#/components/schemas/ReceiptPubkey"}
    pubkey = spec["components"]["schemas"]["ReceiptPubkey"]
    assert set(pubkey["required"]) == {"key_id", "pubkey", "valid_from"}


def test_zk_receipt_batch_proof_is_documented_as_offline_research(spec: dict[str, Any]) -> None:
    proof = spec["components"]["schemas"]["ZkReceiptBatchProof"]
    assert proof["x-kasgate-status"] == "research-trial-offline"
    assert "NOT served" in proof["description"] and "trial" in proof["description"].lower()
    assert (proof["properties"]["n"]["minimum"], proof["properties"]["n"]["maximum"]) == (1, 8)
    assert proof["properties"]["public_inputs_fr_le"]["minItems"] == 2
    served = {pointer for _, node in walk(spec["paths"]) if isinstance(node, dict) for pointer in [node.get("$ref")]}
    assert "#/components/schemas/ZkReceiptBatchProof" not in served  # no gateway operation returns it


# ---------------------------------------------------------------- the documented routes exist on create_app()


def test_core_public_apis_are_documented(spec: dict[str, Any]) -> None:
    paths = spec["paths"]
    expected = {
        "/v1/catalog": {"get"},
        "/v1/catalog/{slug}": {"get"},
        "/v1/quote/{slug}": {"get"},
        "/v1/directory": {"get"},
        "/.well-known/x402": {"get"},
        "/v1/receipts/{txid}": {"get"},
        "/v1/channels/params": {"get"},
        "/v1/channels": {"post"},
        "/v1/pay/config": {"get"},
        "/v1/pay/sessions": {"post"},
        "/v1/pay/sessions/{session_id}": {"get"},
        "/v1/pay/sessions/{session_id}/confirm": {"post"},
        "/v1/prepaid/deposits/quote": {"post"},
        "/v1/prepaid/deposits": {"post", "get"},
        "/v1/prepaid/challenge": {"post"},
        "/v1/prepaid/balance": {"get"},
        "/v1/openapi.json": {"get"},
        "/v1/openapi.yaml": {"get"},
    }
    for path, methods in expected.items():
        assert set(paths[path]) == methods, path


def test_documented_routes_exist_with_matching_parameter_names(spec: dict[str, Any], gateway: FastAPI) -> None:
    live = gateway.openapi()["paths"]
    for path, method, _ in operations(spec):
        if path.startswith("/p/"):
            continue  # hidden from FastAPI's schema; covered by test_proxy_paths_and_methods_match_the_gateway
        if path in live:  # same template string means the same path parameter names
            assert method in live[path], f"{method.upper()} {path} is not served"
        else:
            assert path in {"/v1/openapi.json", "/v1/openapi.yaml", "/llms.txt", "/healthz"} or path in live, path
        assert route_matches(gateway, method, sample_path(path)), f"{method.upper()} {path} has no route"


def test_every_live_core_route_is_documented(spec: dict[str, Any], gateway: FastAPI) -> None:
    documented = {path: set(item) & set(HTTP_METHODS) for path, item in spec["paths"].items()}
    live = gateway.openapi()["paths"]
    missing = [
        f"{method.upper()} {path}"
        for path, item in live.items()
        if path.startswith(LIVE_PREFIXES)
        for method in item
        if method not in documented.get(path, set())
    ]
    assert not missing, missing


# ---------------------------------------------------------------- the served document


async def test_openapi_json_endpoint(spec: dict[str, Any], gateway: FastAPI) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://gateway.test") as client:
        response = await client.get("/v1/openapi.json")
        again = await client.get("/v1/openapi.json")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "public, max-age=300"
    assert response.json() == spec
    assert again.content == response.content
    assert response.json()["openapi"] == "3.1.0"


async def test_openapi_yaml_endpoint(gateway: FastAPI) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway), base_url="http://gateway.test") as client:
        response = await client.get("/v1/openapi.yaml")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/yaml; charset=utf-8"
    assert response.headers["cache-control"] == "public, max-age=300"
    assert response.content == CANONICAL.read_bytes()


def test_loaders_are_cached_immutable_bytes() -> None:
    assert isinstance(openapi_spec.spec_yaml_bytes(), bytes)
    assert openapi_spec.spec_yaml_bytes() is openapi_spec.spec_yaml_bytes()
    assert openapi_spec.spec_json_bytes() is openapi_spec.spec_json_bytes()
