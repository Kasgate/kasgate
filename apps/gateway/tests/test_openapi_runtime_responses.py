"""Validate actual gateway responses against the shipped OpenAPI document."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import Seed, SettingsOverride
from tests.test_agent_budget_self_limits import issue
from tests.test_agent_budgets import _make_account

SPEC: dict[str, Any] = yaml.safe_load(
    (Path(__file__).resolve().parent.parent / "app" / "static" / "kasgate-402.v1.yaml").read_text(encoding="utf-8")
)
ANNOTATIONS = {"description", "default", "format", "discriminator", "title", "examples", "x-kasgate-json-schema"}
SUPPORTED = ANNOTATIONS | {
    "$ref",
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "enum",
    "const",
    "oneOf",
    "allOf",
    "if",
    "then",
    "else",
    "pattern",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minItems",
    "maxItems",
    "minProperties",
}


def resolve(node: Any, document: dict[str, Any] | None = None) -> Any:
    while isinstance(node, dict) and "$ref" in node:
        target: Any = SPEC if document is None else document
        for part in str(node["$ref"])[2:].split("/"):
            target = target[part.replace("~1", "/").replace("~0", "~")]
        node = target
    return node


def is_type(value: Any, kind: str) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "array":
        return isinstance(value, list)
    if kind == "object":
        return isinstance(value, dict)
    raise AssertionError(f"unknown type {kind}")


def same(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    return bool(a == b)


def errors(value: Any, schema: Any, path: str = "$", document: dict[str, Any] | None = None) -> list[str]:
    if isinstance(schema, bool):
        return [] if schema else [f"{path}: value is not allowed"]
    out: list[str] = []
    unknown = set(schema) - SUPPORTED
    assert not unknown, f"{path}: checker does not support {sorted(unknown)}"
    if "$ref" in schema:
        out += errors(value, resolve(schema, document), path, document=document)
    if "type" in schema:
        kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(is_type(value, kind) for kind in kinds):
            return out + [f"{path}: expected {kinds}, got {type(value).__name__}"]
    if "const" in schema and not same(value, schema["const"]):
        out.append(f"{path}: expected {schema['const']!r}, got {value!r}")
    if "enum" in schema and not any(same(value, item) for item in schema["enum"]):
        out.append(f"{path}: {value!r} not in {schema['enum']!r}")
    if is_type(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            out.append(f"{path}: below minimum")
        if "maximum" in schema and value > schema["maximum"]:
            out.append(f"{path}: above maximum")
    if is_type(value, "number"):
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            out.append(f"{path}: not above exclusive minimum")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            out.append(f"{path}: not below exclusive maximum")
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            out.append(f"{path}: too few items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append(f"{path}: too many items")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            out.append(f"{path}: too short")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append(f"{path}: too long")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            out.append(f"{path}: pattern mismatch")
        if schema.get("format") == "date-time":
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    out.append(f"{path}: date-time has no time zone")
            except ValueError:
                out.append(f"{path}: invalid date-time")
    if isinstance(value, dict):
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            out.append(f"{path}: too few properties")
        for key in schema.get("required", []):
            if key not in value:
                out.append(f"{path}: missing {key}")
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key in properties:
                out += errors(item, properties[key], f"{path}.{key}", document=document)
            elif "additionalProperties" in schema:
                out += errors(item, schema["additionalProperties"], f"{path}.{key}", document=document)
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            out += errors(item, schema["items"], f"{path}[{index}]", document=document)
    if "oneOf" in schema:
        matches = sum(not errors(value, branch, path, document=document) for branch in schema["oneOf"])
        if matches != 1:
            out.append(f"{path}: matched {matches} oneOf branches")
    for branch in schema.get("allOf", []):
        out += errors(value, branch, path, document=document)
    if "if" in schema:
        branch = schema.get("then" if not errors(value, schema["if"], path, document=document) else "else")
        if branch is not None:
            out += errors(value, branch, path, document=document)
    return out


def check(response: httpx.Response, status: int, path: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    documented = resolve(SPEC["paths"][path]["get"]["responses"][str(status)])
    body = response.json()
    schema = documented["content"]["application/json"]["schema"]
    assert errors(body, schema) == [], (path, body)
    return cast(dict[str, Any], documented)


@pytest.mark.parametrize(
    ("path", "headers", "code", "field"),
    [
        ("/p/{slug}", {"PAYMENT-SIGNATURE": "!!!"}, "invalid_payment_header", "detail"),
        ("/p/{slug}/{path}", {"X-PAYMENT": "!!!"}, "invalid_payment_header", "detail"),
        ("/p/{slug}", {"PAYMENT-SIGNATURE": "a", "X-PAYMENT": "b"}, "invalid_payment_header", "detail"),
        ("/p/{slug}", {"X-KasGate-Expected-Price-Sompi": "invalid"}, "invalid_price_pin", "message"),
        ("/p/{slug}", {"X-KasGate-Fee-Version": "99"}, "unsupported_fee_version", "message"),
        ("/p/{slug}", {"X-KasGate-Encrypted": "1"}, "private_not_enabled", "message"),
    ],
)
async def test_proxy_bad_requests_match_openapi(
    client: httpx.AsyncClient, seeded: Seed, path: str, headers: dict[str, str], code: str, field: str
) -> None:
    response = await client.get(path.format(slug="weather", path="sub"), headers=headers)
    check(response, 400, path)
    assert response.json()["error"] == code
    assert field in response.json()


@pytest.mark.parametrize(
    ("setting", "field", "other"),
    [
        ("rl_proxy_per_ip_per_minute", "detail", "message"),
        ("rl_unpaid_proxy_per_minute", "message", "detail"),
    ],
)
async def test_proxy_rate_limits_match_openapi(
    client: httpx.AsyncClient, seeded: Seed, override_settings: SettingsOverride, setting: str, field: str, other: str
) -> None:
    override_settings(**{setting: 1})
    assert (await client.get("/p/weather")).status_code == 402
    response = await client.get(
        "/p/weather/sub",
    )
    check(response, 429, "/p/{slug}/{path}")
    body = response.json()
    assert body["error"] == "rate_limited"
    assert field in body and other not in body
    if field == "detail":
        assert body["retry_after"] == int(response.headers["retry-after"])
    else:
        assert "retry_after" not in body


@pytest.mark.parametrize("headers", [{}, {"X-KasGate-Agent-Key": "private-value"}])
async def test_directory_response_matches_openapi(
    client: httpx.AsyncClient, seeded: Seed, headers: dict[str, str]
) -> None:
    response = await client.get("/v1/directory", headers=headers)
    documented = check(response, 200, "/v1/directory")
    cache = resolve(documented["headers"]["Cache-Control"])
    assert errors(response.headers["cache-control"], cache["schema"]) == []
    expected = "private, no-store" if headers else "public, s-maxage=45, stale-while-revalidate=60"
    assert response.headers["cache-control"] == expected
    body = response.json()
    manifest = SPEC["components"]["schemas"]["DirectoryManifest"]
    assert body["platform_fee_bps"] == manifest["properties"]["platform_fee_bps"]["default"] == 100
    entries = body["endpoints"]
    assert any(entry["slug"] == "weather" for entry in entries)
    fields = {
        "price_updated_at",
        "previous_price_sompi",
        "price_spike_warning",
        "circuit_broken",
        "circuit_broken_until",
        "reputation_score",
        "dispute_count_30d",
        "paid_calls_30d",
        "success_rate_30d",
        "is_new",
        "reputation_thresholds",
    }
    documented_fields = SPEC["components"]["schemas"]["DirectoryEntry"]["properties"]
    for entry in entries:
        check_entry = errors(entry, {"$ref": "#/components/schemas/DirectoryEntry"})
        assert check_entry == []
        assert fields <= set(entry)
        assert fields <= set(documented_fields)
        assert set(entry) <= set(documented_fields)


async def test_agent_limits_response_matches_openapi(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, owner_key = await _make_account(sessionmaker)
    expiry = datetime.now(UTC).replace(microsecond=0) + timedelta(days=30)
    for expires_at in (None, expiry):
        key, _ = await issue(client, owner_key, expires_at=expires_at)
        response = await client.get("/v1/agent/limits", headers={"X-KasGate-Agent-Key": key})
        check(response, 200, "/v1/agent/limits")
    missing = await client.get("/v1/agent/limits")
    check(missing, 401, "/v1/agent/limits")


def test_proxy_error_schemas_reject_incomplete_or_mixed_bodies() -> None:
    schemas = SPEC["components"]["schemas"]
    bad = schemas["ProxyBadRequestError"]
    limited = schemas["ProxyRateLimitedError"]
    assert errors({"error": "invalid_payment_header"}, bad)
    assert errors({"error": "invalid_payment_header", "detail": "x", "message": "x"}, bad)
    assert errors({"error": "invalid_price_pin", "message": "x"}, bad)
    assert errors({"error": "rate_limited", "detail": "x"}, limited)
    assert errors({"error": "rate_limited", "detail": "x", "retry_after": "1"}, limited)
    assert errors({"error": "rate_limited", "message": "x", "retry_after": 1}, limited)
