"""Serves the canonical OpenAPI 3.1 document (KCOS-16): GET /v1/openapi.json and GET /v1/openapi.yaml.

The canonical file is docs/openapi/kasgate-402.v1.yaml. The Docker build context is apps/gateway, which cannot read
../../docs, so the image ships a byte-identical copy at app/static/kasgate-402.v1.yaml (tests/test_openapi_contract.py
asserts the two files never drift). Both bodies are cached as immutable bytes: the file is read and parsed once.
"""

import functools
import json
from pathlib import Path
from typing import Final

import yaml
from fastapi import APIRouter
from fastapi.responses import Response

SPEC_PATH: Final = Path(__file__).resolve().parent / "static" / "kasgate-402.v1.yaml"
CACHE_CONTROL: Final = "public, max-age=300"
JSON_MEDIA_TYPE: Final = "application/json"
YAML_MEDIA_TYPE: Final = "application/yaml; charset=utf-8"

router = APIRouter(prefix="/v1", tags=["system"])


@functools.lru_cache(maxsize=1)
def spec_yaml_bytes() -> bytes:
    """The canonical YAML exactly as shipped."""
    return SPEC_PATH.read_bytes()


@functools.lru_cache(maxsize=1)
def spec_json_bytes() -> bytes:
    """The same document parsed from the canonical YAML and serialised as compact UTF-8 JSON."""
    document = yaml.safe_load(spec_yaml_bytes())
    return json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


@router.get("/openapi.json", include_in_schema=False)
async def openapi_json() -> Response:
    return Response(content=spec_json_bytes(), media_type=JSON_MEDIA_TYPE, headers={"Cache-Control": CACHE_CONTROL})


@router.get("/openapi.yaml", include_in_schema=False)
async def openapi_yaml() -> Response:
    return Response(content=spec_yaml_bytes(), media_type=YAML_MEDIA_TYPE, headers={"Cache-Control": CACHE_CONTROL})
