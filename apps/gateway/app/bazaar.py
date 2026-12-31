"""x402 bazaar discovery metadata derived from public listings and built in feed response models."""

import copy
import functools
import re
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
