"""Serves the canonical OpenAPI 3.1 document (KCOS-16): GET /v1/openapi.json and GET /v1/openapi.yaml.

The canonical file is docs/openapi/kasgate-402.v1.yaml. The Docker build context is apps/gateway, which cannot read
../../docs, so the image ships a byte-identical copy at app/static/kasgate-402.v1.yaml (tests/test_openapi_contract.py
asserts the two files never drift). The canonical file describes Kaspa Testnet-10 and names the Testnet-10 gateway
https://gw-testnet.kasgate.app as its server.

One gateway image serves both networks, so the served document is rendered for the deployment's network:
* kaspa:testnet-10: the canonical text, unchanged apart from the public server when PUBLIC_BASE_URL is a custom
  public https origin.
* kaspa:mainnet: the server becomes this deployment's public https origin (https://gw.kasgate.app by default) and the
  deployment sentence describes Kaspa Mainnet.
Both renderings declare the built in endpoints' query parameters on the paid /p/{slug} operations.
"""

import functools
import json
from pathlib import Path
from typing import Any, Final

import yaml
from fastapi import APIRouter
from fastapi.responses import Response

from app.catalog_schemas import public_gateway_base_url
from app.config import Settings, get_settings

SPEC_PATH: Final = Path(__file__).resolve().parent / "static" / "kasgate-402.v1.yaml"
CACHE_CONTROL: Final = "public, max-age=300"
JSON_MEDIA_TYPE: Final = "application/json"
YAML_MEDIA_TYPE: Final = "application/yaml; charset=utf-8"

MAINNET_NETWORK: Final = "kaspa:mainnet"
TESTNET_SERVER: Final = "https://gw-testnet.kasgate.app"
TESTNET_SERVER_LINE: Final = "- url: https://gw-testnet.kasgate.app\n  description: KasGate gateway, Kaspa Testnet-10"
TESTNET_DEPLOYMENT_SENTENCE: Final = (
    "**This deployment runs on Kaspa Testnet-10\n    only**: every amount is testnet KAS with no real-world value."
)
MAINNET_DEPLOYMENT_SENTENCE: Final = (
    "**This deployment runs on Kaspa Mainnet**: every amount is real KAS settled on the Kaspa Mainnet."
)

router = APIRouter(prefix="/v1", tags=["system"])


@functools.lru_cache(maxsize=1)
def spec_yaml_bytes() -> bytes:
    """The canonical YAML exactly as shipped."""
    return SPEC_PATH.read_bytes()


def rendered_yaml_text(settings: Settings) -> str:
    """Canonical YAML text adjusted to this deployment's network and public server."""
    text = spec_yaml_bytes().decode("utf-8")
    base = public_gateway_base_url(settings)
    if settings.kaspa_network == MAINNET_NETWORK:
        server_line = f"- url: {base}\n  description: KasGate gateway, Kaspa Mainnet"
        if TESTNET_SERVER_LINE not in text or TESTNET_DEPLOYMENT_SENTENCE not in text:
            raise RuntimeError("canonical OpenAPI server block or deployment sentence changed")
        text = text.replace(TESTNET_SERVER_LINE, server_line, 1)
        return text.replace(TESTNET_DEPLOYMENT_SENTENCE, MAINNET_DEPLOYMENT_SENTENCE, 1)
    if base != TESTNET_SERVER:
        text = text.replace("- url: " + TESTNET_SERVER + "\n", "- url: " + base + "\n", 1)
    return text


@functools.lru_cache(maxsize=8)
def _rendered(kaspa_network: str, public_base_url: str) -> tuple[bytes, bytes]:
    settings = get_settings().model_copy(update={"kaspa_network": kaspa_network, "public_base_url": public_base_url})
    text = rendered_yaml_text(settings)
    document: Any = yaml.safe_load(text)
    json_bytes = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return json_bytes, text.encode("utf-8")


def rendered_spec(settings: Settings | None = None) -> tuple[bytes, bytes]:
    """(json bytes, yaml bytes) of the OpenAPI document rendered for this deployment."""
    current = settings if settings is not None else get_settings()
    return _rendered(current.kaspa_network, current.public_base_url)


@functools.lru_cache(maxsize=1)
def spec_json_bytes() -> bytes:
    """The canonical document parsed from the shipped YAML and serialised as compact UTF-8 JSON."""
    document = yaml.safe_load(spec_yaml_bytes())
    return json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


@router.get("/openapi.json", include_in_schema=False)
async def openapi_json() -> Response:
    return Response(content=rendered_spec()[0], media_type=JSON_MEDIA_TYPE, headers={"Cache-Control": CACHE_CONTROL})


@router.get("/openapi.yaml", include_in_schema=False)
async def openapi_yaml() -> Response:
    return Response(content=rendered_spec()[1], media_type=YAML_MEDIA_TYPE, headers={"Cache-Control": CACHE_CONTROL})
