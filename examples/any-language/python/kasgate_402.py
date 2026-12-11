"""Thin KasGate HTTP 402 helper (Python 3.8+, standard library only).

Flow (prepaid / channel-free path, so no transaction signing is needed here):

1. `GET <gateway><endpoint>` -> `402` + `PAYMENT-REQUIRED` header (Base64 JSON) / JSON challenge body.
2. Retry with `X-KasGate-Prepaid: <token>` -> `200` + `X-KasGate-Prepaid-Receipt` (Base64 JSON, carries `debitId`).
3. `GET /v1/receipts/{txid}` with `txid = "prepaid:" + debitId` -> signed `kasgate-receipt-v1`.

The prepaid token is the complete `X-KasGate-Prepaid` header value: `Base64(JSON{nonce, signature})`. The
signature covers a per-call debit challenge (`POST /v1/prepaid/challenge`) and a nonce is single-use, so a fresh
token is needed for every paid call. The full Python SDK (`packages/buyer-sdk`, `KasGateClient.prepaid_request`) does
the challenge, the Schnorr signing and the retry for you; this helper is for clients that already hold a signed
value (or sign with their own library): it only sends the token and never signs, stores or prints it.
Testnet-10 only.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

DEFAULT_GATEWAY_URL = "https://gw-kasgate.dagvault.io"
DEFAULT_ENDPOINT_PATH = "/p/kas-price"
DEFAULT_TIMEOUT_SECONDS = 20.0

HEADER_PAYMENT_REQUIRED = "PAYMENT-REQUIRED"
HEADER_PREPAID = "X-KasGate-Prepaid"
HEADER_PREPAID_RECEIPT = "X-KasGate-Prepaid-Receipt"
HEADER_RESPONSE_HASH = "X-KasGate-Response-Hash"
HEADER_ENCRYPTED = "X-KasGate-Encrypted"  # Private 402: exactly "1"
HEADER_REQUEST_TARGET = "X-KasGate-Request-Target"  # Private 402: optional routing hint
RECEIPT_SCHEME = "kasgate-receipt-v1"

# On-chain txid (64 lowercase hex) or a prepaid receipt id: the only shapes `GET /v1/receipts/{txid}` serves here.
TXID_RE = re.compile(r"^(?:[0-9a-f]{64}|prepaid:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
_LOCAL_HTTP = ("http://127.0.0.1", "http://localhost", "http://[::1]")


class KasGateError(Exception):
    """A request, protocol or validation failure (example exit code 1)."""


class ConfigError(KasGateError):
    """Missing or unsafe configuration (example exit code 2)."""


@dataclass(frozen=True)
class Config:
    gateway_url: str = DEFAULT_GATEWAY_URL
    endpoint_path: str = DEFAULT_ENDPOINT_PATH
    prepaid_token: Optional[str] = field(default=None, repr=False)  # never printed
    encrypted: bool = False
    request_target: Optional[str] = None
    timeout: float = DEFAULT_TIMEOUT_SECONDS

    @property
    def endpoint_url(self) -> str:
        return self.gateway_url + self.endpoint_path

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        env = os.environ if env is None else env
        base = (env.get("KASGATE_GATEWAY_URL") or DEFAULT_GATEWAY_URL).strip().rstrip("/")
        path = (env.get("KASGATE_ENDPOINT_PATH") or DEFAULT_ENDPOINT_PATH).strip()
        if not path.startswith("/"):
            path = "/" + path
        # The token rides in a header, so never send it over cleartext HTTP to a remote host.
        if not (base.startswith("https://") or base.startswith(_LOCAL_HTTP)):
            raise ConfigError("KASGATE_GATEWAY_URL must be https:// (http:// is only allowed for localhost)")
        target = env.get("KASGATE_REQUEST_TARGET") or None
        if target is not None and re.search(r"[\x00-\x1f\x7f]", target):
            raise ConfigError("KASGATE_REQUEST_TARGET contains control characters")
        try:
            timeout = float(env.get("KASGATE_TIMEOUT_SECONDS") or DEFAULT_TIMEOUT_SECONDS)
        except ValueError:
            raise ConfigError("KASGATE_TIMEOUT_SECONDS must be a number") from None
        return cls(
            gateway_url=base,
            endpoint_path=path,
            prepaid_token=(env.get("KASGATE_PREPAID_TOKEN") or "").strip() or None,
            encrypted=(env.get("KASGATE_ENCRYPTED") or "").strip().lower() in ("1", "true", "yes"),
            request_target=target,
            timeout=timeout,
        )


@dataclass(frozen=True)
class Response:
    status: int
    headers: Dict[str, str]  # lower-cased names
    body: bytes

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: a 3xx must not carry the prepaid token to another URL."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_get(url: str, headers: Mapping[str, str], timeout: float) -> Response:
    # An explicit User-Agent: the gateway's CDN rejects urllib's default "Python-urllib/3.x" with a 403.
    merged = {"User-Agent": "kasgate-examples-python/0.1", **headers}
    request = urllib.request.Request(url, headers=merged, method="GET")
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            return Response(resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read())
    except urllib.error.HTTPError as exc:  # 4xx/5xx and the 3xx we refuse to follow
        with exc:
            return Response(exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read())
    except (urllib.error.URLError, OSError) as exc:
        raise KasGateError(f"GET {url} failed: {type(exc).__name__}") from None


def private_402_headers(cfg: Config) -> Dict[str, str]:
    """Optional Private 402 headers, sent on both the 402 probe and the paid retry."""
    headers: Dict[str, str] = {}
    if cfg.encrypted:
        headers[HEADER_ENCRYPTED] = "1"
    if cfg.request_target:
        headers[HEADER_REQUEST_TARGET] = cfg.request_target
    return headers


def request_challenge(cfg: Config) -> Response:
    """Step 1: unpaid call; a payment-gated endpoint answers 402."""
    return http_get(cfg.endpoint_url, private_402_headers(cfg), cfg.timeout)


def parse_challenge(resp: Response) -> Tuple[Dict[str, Any], str]:
    """Return (challenge, source). The PAYMENT-REQUIRED header is Base64 JSON (raw JSON is tolerated); prepaid-only
    endpoints send no header, so fall back to the JSON body."""
    header = resp.headers.get(HEADER_PAYMENT_REQUIRED.lower(), "").strip()
    try:
        if header:
            raw = header.encode() if header.startswith("{") else base64.b64decode(header, validate=True)
            value = json.loads(raw)
            source = "header"
        else:
            value, source = resp.json(), "body"
    except (ValueError, binascii.Error):
        raise KasGateError("402 response carries no readable PAYMENT-REQUIRED header or JSON challenge") from None
    if not isinstance(value, dict):
        raise KasGateError("402 challenge is not a JSON object")
    return value, source


def challenge_schemes(challenge: Mapping[str, Any]) -> List[str]:
    accepts = challenge.get("accepts")
    entries = accepts if isinstance(accepts, list) else [challenge]
    return [str(e["scheme"]) for e in entries if isinstance(e, dict) and "scheme" in e]


def pay_with_prepaid(cfg: Config) -> Response:
    """Step 2: retry the same request with the prepaid debit header."""
    if not cfg.prepaid_token:
        raise ConfigError("KASGATE_PREPAID_TOKEN is not set")
    headers = private_402_headers(cfg)
    headers[HEADER_PREPAID] = cfg.prepaid_token
    return http_get(cfg.endpoint_url, headers, cfg.timeout)


def receipt_txid(resp: Response) -> str:
    """The receipt id of a prepaid call: `prepaid:<debitId>` from X-KasGate-Prepaid-Receipt."""
    header = resp.headers.get(HEADER_PREPAID_RECEIPT.lower())
    if not header:
        raise KasGateError(f"paid response has no {HEADER_PREPAID_RECEIPT} header")
    try:
        receipt = json.loads(base64.b64decode(header, validate=True))
        debit_id, status = receipt["debitId"], receipt.get("status")
    except (ValueError, binascii.Error, KeyError, TypeError):
        raise KasGateError(f"{HEADER_PREPAID_RECEIPT} header is malformed") from None
    if status != "debited":
        raise KasGateError(f"prepaid debit status is {status!r}, expected 'debited'")
    return validate_txid(f"prepaid:{debit_id}")


def validate_txid(txid: str) -> str:
    """Reject anything but a 64-hex txid or `prepaid:<uuid>`: the id is spliced into a URL path."""
    if not isinstance(txid, str) or not TXID_RE.fullmatch(txid):
        raise KasGateError("receipt id from the gateway has an unexpected format; refusing to use it in a URL")
    return txid


def receipt_url(cfg: Config, txid: str) -> str:
    return f"{cfg.gateway_url}/v1/receipts/{urllib.parse.quote(validate_txid(txid), safe='')}"


def fetch_receipt(cfg: Config, txid: str, paid: Optional[Response] = None) -> Tuple[Dict[str, Any], str]:
    """Step 3: `GET /v1/receipts/{txid}` and run the checks that need no key material.

    Checks scheme, txid and (when the paid response carried `X-KasGate-Response-Hash`) the response hash. It does NOT
    verify `gateway_signature`: use `kasgate_client` `verify_receipt` (packages/buyer-sdk) for that.
    """
    url = receipt_url(cfg, txid)
    resp = http_get(url, {}, cfg.timeout)
    if resp.status != 200:
        raise KasGateError(f"GET {url} -> {resp.status} (receipt not available)")
    try:
        receipt = resp.json()
    except ValueError:
        raise KasGateError("receipt response is not JSON") from None
    if not isinstance(receipt, dict) or receipt.get("scheme") != RECEIPT_SCHEME:
        raise KasGateError(f"receipt scheme is not {RECEIPT_SCHEME}")
    if receipt.get("txid") != txid:
        raise KasGateError("receipt txid does not match the requested txid")
    expected = (paid.headers.get(HEADER_RESPONSE_HASH.lower()) if paid else None) or None
    if expected and receipt.get("response_sha256") != expected.lower():
        raise KasGateError("receipt response_sha256 does not match X-KasGate-Response-Hash")
    return receipt, url
