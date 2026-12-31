"""x402 bazaar discovery metadata derived from public listings and built in feed response models."""

import copy
import functools
import re
import unicodedata
from typing import Any, Final

from app.catalog_schemas import BUILTIN_SLUGS, listing_input_schema

BODY_METHODS: Final = frozenset({"POST", "PUT", "PATCH"})
GENERIC_BODY: Final[dict[str, Any]] = {"type": "object", "additionalProperties": True}


def _inline_definitions(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline Pydantic definitions so an embedded copy resolves independently of the containing document."""
    definitions: dict[str, Any] = schema.get("$defs", {})
    root = {key: value for key, value in schema.items() if key != "$defs"}

    def visit(value: Any, stack: tuple[str, ...]) -> Any:
        if isinstance(value, list):
            return [visit(item, stack) for item in value]
        if not isinstance(value, dict):
            return value
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref[len("#/$defs/") :]
            if name in stack:
                target = definitions[name]
                return {"type": target.get("type", "object")}
            resolved = visit(definitions[name], (*stack, name))
            rest = {key: visit(item, stack) for key, item in value.items() if key != "$ref"}
            return {**resolved, **rest}
        return {key: visit(item, stack) for key, item in value.items()}

    result: dict[str, Any] = visit(root, ())
    return result


@functools.lru_cache(maxsize=1)
def _builtin_outputs() -> dict[str, dict[str, Any]]:
    from fastapi.routing import APIRoute
    from pydantic import BaseModel

    from app import feeds, kaspa_l1_feeds, utility_feeds, utility_pack

    outputs: dict[str, dict[str, Any]] = {}
    for module in (feeds, utility_feeds, utility_pack, kaspa_l1_feeds):
        for route in module.router.routes:
            if not isinstance(route, APIRoute):
                continue
            slug = route.path.rsplit("/", 1)[-1]
            model = route.response_model
            if isinstance(model, type) and issubclass(model, BaseModel):
                outputs[slug] = _inline_definitions(model.model_json_schema(mode="serialization", by_alias=True))
            elif str(route.endpoint.__annotations__.get("return")) == "dict[str, Any]":
                outputs[slug] = {"type": "object"}
    return outputs


def listing_output_schema(
    slug: str,
    name: str | None = None,
    description: str | None = None,
    stored: object = None,
    *,
    subpath: bool = False,
) -> dict[str, Any]:
    if isinstance(stored, dict) and stored:
        return copy.deepcopy(stored)
    if not subpath:
        builtin = _builtin_outputs().get(slug)
        if builtin is not None:
            return copy.deepcopy(builtin)
    # Merchant upstreams relay their own response. Use only the public listing text.
    text = description or name
    return {"description": text} if text else {}


def bazaar_extension(
    *,
    slug: str,
    method: str,
    input_schema: dict[str, Any],
    output_schema: dict[str, Any],
    path: str = "",
) -> dict[str, Any]:
    method = method.upper()
    info_input: dict[str, Any] = {"type": "http", "method": method}
    properties: dict[str, Any] = {
        "type": {"type": "string", "const": "http"},
        "method": {"type": "string", "enum": [method]},
    }
    required = ["type", "method"]
    if method in BODY_METHODS:
        info_input["bodyType"] = "json"
        properties["bodyType"] = {"type": "string", "enum": ["json"]}
        required.append("bodyType")
        if slug in BUILTIN_SLUGS:
            # Built in listings describe query parameters.
            properties["queryParams"] = copy.deepcopy(input_schema)
        else:
            # A merchant listing's stored schema describes its input; forward body is JSON.
            info_input["body"] = {}
            properties["body"] = copy.deepcopy(input_schema)
    else:
        properties["queryParams"] = copy.deepcopy(input_schema)

    extension: dict[str, Any] = {}
    names = re.findall(r"\{([^{}]+)\}", path)
    if names:
        properties["pathParams"] = {
            "type": "object",
            "properties": {name: {"type": "string"} for name in names},
            "required": names,
        }
        extension["routeTemplate"] = re.sub(r"\{([^{}]+)\}", r":\1", path)

    extension["info"] = {"input": info_input, "output": {"type": "json"}}
    extension["schema"] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "input": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": True,
            },
            "output": {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "example": copy.deepcopy(output_schema),
                },
                "required": ["type"],
            },
        },
        "required": ["input"],
    }
    return extension


def endpoint_bazaar(endpoint: Any, method: str, *, path: str = "", subpath: bool = False) -> dict[str, Any]:
    return bazaar_extension(
        slug=endpoint.slug,
        method=method,
        input_schema=listing_input_schema(endpoint.slug, getattr(endpoint, "input_schema", None)),
        output_schema=listing_output_schema(
            endpoint.slug,
            endpoint.name,
            endpoint.description,
            getattr(endpoint, "output_schema", None),
            subpath=subpath,
        ),
        path=path,
    )


HEADER_DESCRIPTION_CHARS: Final = 300
HEADER_NAME_CHARS: Final = 120
PAYMENT_REQUIRED_HEADER_LIMIT: Final = 8 * 1024
_ANNOTATIONS: Final = frozenset({"description", "title", "$comment"})
_OPTIONAL_ANNOTATIONS: Final = frozenset({"description", "title", "$comment", "examples", "example", "default"})
_SCHEMA_MAPS: Final = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies"}
)
_SCHEMA_LISTS: Final = frozenset({"allOf", "anyOf", "oneOf", "prefixItems", "items"})
_SCHEMA_CHILDREN: Final = frozenset(
    {
        "items",
        "additionalItems",
        "additionalProperties",
        "not",
        "if",
        "then",
        "else",
        "contains",
        "propertyNames",
        "unevaluatedProperties",
        "unevaluatedItems",
        "contentSchema",
    }
)


def _regional(ch: str) -> bool:
    return 0x1F1E6 <= ord(ch) <= 0x1F1FF


def _continues_character(ch: str) -> bool:
    cp = ord(ch)
    return (
        unicodedata.category(ch) in {"Mn", "Mc", "Me"}
        or ch == "\u200d"
        or 0x1F3FB <= cp <= 0x1F3FF
        or 0xE0020 <= cp <= 0xE007F
        or 0xFE00 <= cp <= 0xFE0F
        or 0xE0100 <= cp <= 0xE01EF
    )


def header_text(value: str, limit: int = HEADER_DESCRIPTION_CHARS, *, words: bool = True) -> str:
    """Remove control characters and shorten text without splitting a Unicode character or a word."""
    cleaned = "".join(ch for ch in value if unicodedata.category(ch) not in {"Cc", "Cs", "Zl", "Zp"})
    if len(cleaned) <= limit:
        return cleaned
    end = max(limit, 0)
    while end > 0 and (cleaned[end - 1] == "\u200d" or _continues_character(cleaned[end])):
        end -= 1
    if end > 0 and _regional(cleaned[end]):
        start = end
        while start > 0 and _regional(cleaned[start - 1]):
            start -= 1
        if (end - start) % 2:
            end -= 1
    prefix = cleaned[:end]
    if words and end > 0 and not cleaned[end].isspace() and not prefix[-1:].isspace():
        boundary = max((i for i, ch in enumerate(prefix) if ch.isspace()), default=-1)
        if boundary >= limit // 2:
            prefix = prefix[:boundary]
    return prefix.rstrip()


def _header_schema(schema: Any, *, compact: bool = False, depth: int = 0) -> Any:
    if depth > 12:
        raise ValueError("schema is too deeply nested for the payment header")
    if not isinstance(schema, dict):
        return copy.deepcopy(schema)
    result: dict[str, Any] = {}
    for key, value in schema.items():
        if compact and key in _OPTIONAL_ANNOTATIONS:
            continue
        if key in _ANNOTATIONS and isinstance(value, str):
            result[key] = header_text(value)
        elif key in _SCHEMA_MAPS and isinstance(value, dict):
            result[key] = {
                name: _header_schema(child, compact=compact, depth=depth + 1) for name, child in value.items()
            }
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            result[key] = [_header_schema(child, compact=compact, depth=depth + 1) for child in value]
        elif key in _SCHEMA_CHILDREN:
            result[key] = _header_schema(value, compact=compact, depth=depth + 1)
        else:
            result[key] = copy.deepcopy(value)
    return result


def header_bazaar_candidates(
    endpoint: Any, method: str, *, path: str = "", subpath: bool = False
) -> list[dict[str, Any]]:
    """Bounded bazaar metadata for PAYMENT-REQUIRED, from most to least detailed.

    Discovery documents keep using endpoint_bazaar(), which retains the full listing.
    """
    description = getattr(endpoint, "description", None)
    name = getattr(endpoint, "name", None)
    text = header_text(description) if description else ""
    if not text and name:
        text = header_text(name, HEADER_NAME_CHARS)
    input_schema = listing_input_schema(endpoint.slug, getattr(endpoint, "input_schema", None))
    stored_output = getattr(endpoint, "output_schema", None)
    if isinstance(stored_output, dict) and stored_output:
        output_schema: dict[str, Any] = copy.deepcopy(stored_output)
    elif not subpath and (builtin := _builtin_outputs().get(endpoint.slug)) is not None:
        output_schema = copy.deepcopy(builtin)
    else:
        output_schema = {"description": text} if text else {}

    request_method = header_text(method, 16, words=False).upper()

    def build(inputs: dict[str, Any], outputs: dict[str, Any]) -> dict[str, Any]:
        return bazaar_extension(
            slug=endpoint.slug,
            method=request_method,
            input_schema=inputs,
            output_schema=outputs,
            path=path,
        )

    generic = {"type": "object", "additionalProperties": True}
    short_output: dict[str, Any] = {"description": header_text(text, 120)} if text else dict(generic)
    candidates: list[dict[str, Any]] = []
    try:
        candidates.append(build(_header_schema(input_schema), _header_schema(output_schema)))
        compact_input = _header_schema(input_schema, compact=True)
        compact_output = _header_schema(output_schema, compact=True)
        candidates.append(build(compact_input, compact_output))
        candidates.append(build(compact_input, short_output))
    except ValueError:
        pass
    candidates.append(build(dict(generic), short_output))
    candidates.append(build(dict(generic), dict(generic)))
    return candidates
