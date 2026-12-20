"""GateKeeper v2 Phase 1 (GK-2.1): versioned, fail-closed policy manifest and matching helpers."""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

POLICY_SCHEMA_VERSION: Literal["gatekeeper.policy.v2"] = "gatekeeper.policy.v2"
POLICY_PATH_ENV = "GATEKEEPER_POLICY_PATH"
MAX_POLICY_BYTES = 1_048_576
MAX_SOMPI = (1 << 63) - 1
MAX_USD_DECIMALS = 6
MAX_RULES = 1000

_USD_RE = re.compile(r"^(0|[1-9][0-9]{0,15})(\.[0-9]{1,6})?$")
_ID_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_PCT_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_BAD_PATH_CHARS = re.compile(r"[\x00-\x20\x7f\\]")


class PolicyError(ValueError):
    """Raised when a policy manifest is malformed or violates fail-closed validation rules."""


class RouteRejected(ValueError):
    """Raised when a request path or origin cannot be canonicalized safely."""


# --------------------------------------------------------------------------------------------------------------------
# Canonicalization helpers
# --------------------------------------------------------------------------------------------------------------------


def canonical_origin(value: object) -> str:
    """Return `scheme://host[:port]` lowercased with default :443/:80 stripped; reject anything non-canonical."""
    if not isinstance(value, str) or value == "" or value != value.strip() or not value.isascii():
        raise RouteRejected("origin must be a non-empty ASCII string")
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in value) or "\\" in value or "%" in value:
        raise RouteRejected("origin contains forbidden characters")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError as exc:
        raise RouteRejected("origin is malformed") from exc
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise RouteRejected("origin scheme must be http or https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise RouteRejected("origin must not contain credentials")
    if parts.query or parts.fragment or "?" in value or "#" in value:
        raise RouteRejected("origin must not contain a query or fragment")
    if parts.path not in {"", "/"}:
        raise RouteRejected("origin must not contain a path")
    host = parts.hostname
    if not host or not _HOST_RE.fullmatch(host) or ".." in host:
        raise RouteRejected("origin host is malformed")
    if port is not None and not 1 <= port <= 65535:
        raise RouteRejected("origin port is out of range")
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _decode_segment(segment: str) -> str:
    """Percent-decode a segment; reject encoded dots, slashes, backslashes, double-encoding and control bytes."""
    out: list[str] = []
    index = 0
    while index < len(segment):
        ch = segment[index]
        if ch == "%":
            match = _PCT_RE.match(segment, index)
            if match is None:
                raise RouteRejected("malformed percent-encoding")
            decoded = chr(int(match.group(1), 16))
            if decoded in {".", "/", "\\", "%"} or ord(decoded) < 0x20 or ord(decoded) == 0x7F:
                raise RouteRejected("encoded traversal or delimiter characters are not allowed")
            out.append(decoded)
            index += 3
            continue
        out.append(ch)
        index += 1
    return "".join(out)


def normalize_route(path: object) -> str:
    """Normalize a URL path: strip query/fragment, decode safe escapes, resolve `.` and `..`, collapse slashes.

    Raises RouteRejected for traversal escaping the root, encoded traversal (`%2e%2e`, `%2f`, `%5c`, `%25`),
    backslashes, control characters or non-absolute paths.
    """
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise RouteRejected("route must be an absolute path")
    raw = path.split("#", 1)[0].split("?", 1)[0]
    if _BAD_PATH_CHARS.search(raw) or not raw.isascii():
        raise RouteRejected("route contains forbidden characters")
    stack: list[str] = []
    for segment in raw.split("/"):
        if segment == "":
            continue
        decoded = _decode_segment(segment)
        if decoded == ".":
            continue
        if decoded == "..":
            if not stack:
                raise RouteRejected("route traversal escapes the root")
            stack.pop()
            continue
        if "/" in decoded or "\\" in decoded:
            raise RouteRejected("route contains encoded delimiters")
        stack.append(decoded)
    return "/" + "/".join(stack)


def route_matches_prefix(route: str, prefix: str) -> bool:
    """Segment-boundary prefix match on already-normalized routes (`/` matches everything)."""
    if prefix == "/":
        return True
    return route == prefix or route.startswith(prefix + "/")


def normalize_route_prefix(prefix: object) -> str:
    normalized = normalize_route(prefix)
    return normalized


def parse_usd(value: object, name: str) -> Decimal:
    """Parse a USD amount given as a decimal string (preferred) or a non-negative int; floats are rejected."""
    if isinstance(value, bool):
        raise PolicyError(f"{name} must be a decimal string")
    if isinstance(value, int):
        if value < 0:
            raise PolicyError(f"{name} must be non-negative")
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise PolicyError(f"{name} must be a decimal string (floats are not allowed)")
    if not _USD_RE.fullmatch(text):
        raise PolicyError(f"{name} must be a non-negative decimal with at most {MAX_USD_DECIMALS} decimals")
    try:
        return Decimal(text)
    except InvalidOperation as exc:  # pragma: no cover - regex already guarantees validity
        raise PolicyError(f"{name} is not a valid decimal") from exc


def usd_to_micro(value: Decimal) -> int:
    """Exact conversion of a USD Decimal (at most 6 decimals) to integer micro-USD."""
    scaled = value * 1_000_000
    integral = scaled.to_integral_value()
    if scaled != integral:
        raise ValueError("USD value has more than 6 decimal places")
    return int(integral)


# --------------------------------------------------------------------------------------------------------------------
# Manifest models
# --------------------------------------------------------------------------------------------------------------------


class EndpointRule(BaseModel):
    """A merchant / origin / route-prefix matcher. All present fields must match (AND)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    merchant_id: str | None = None
    origin: str | None = None
    route_prefix: str | None = None

    @field_validator("merchant_id")
    @classmethod
    def _merchant(cls, value: str | None) -> str | None:
        if value is not None and not _ID_RE.fullmatch(value):
            raise ValueError("merchant_id is malformed")
        return value

    @field_validator("origin")
    @classmethod
    def _origin(cls, value: str | None) -> str | None:
        return None if value is None else canonical_origin(value)

    @field_validator("route_prefix")
    @classmethod
    def _prefix(cls, value: str | None) -> str | None:
        return None if value is None else normalize_route_prefix(value)

    @model_validator(mode="after")
    def _at_least_one(self) -> EndpointRule:
        if self.merchant_id is None and self.origin is None and self.route_prefix is None:
            raise ValueError("rule must specify merchant_id, origin or route_prefix")
        return self

    def matches(self, merchant_id: str | None, origin: str | None, route: str | None) -> bool:
        if self.merchant_id is None and self.origin is None and self.route_prefix is None:
            return False
        if self.merchant_id is not None and self.merchant_id != merchant_id:
            return False
        if self.origin is not None and self.origin != origin:
            return False
        return not (
            self.route_prefix is not None and (route is None or not route_matches_prefix(route, self.route_prefix))
        )


_SompiCap = StrictInt | None


class GateKeeperPolicy(BaseModel):
    """Versioned GateKeeper v2 policy manifest (`gatekeeper.policy.v2`)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal["gatekeeper.policy.v2"]
    max_per_call_sompi: _SompiCap = Field(default=None, ge=0, le=MAX_SOMPI)
    max_hourly_sompi: _SompiCap = Field(default=None, ge=0, le=MAX_SOMPI)
    max_daily_sompi: _SompiCap = Field(default=None, ge=0, le=MAX_SOMPI)
    max_monthly_sompi: _SompiCap = Field(default=None, ge=0, le=MAX_SOMPI)
    max_per_call_usd: str | None = None
    max_hourly_usd: str | None = None
    max_daily_usd: str | None = None
    max_monthly_usd: str | None = None
    max_quote_age_sec: StrictInt = Field(default=60, gt=0, le=86_400)
    max_deviation_bps: StrictInt | None = Field(default=None, ge=0, le=10_000)
    allowlist_only: StrictBool = False
    allowlist: tuple[EndpointRule, ...] = Field(default=(), max_length=MAX_RULES)
    denylist: tuple[EndpointRule, ...] = Field(default=(), max_length=MAX_RULES)

    @field_validator("allowlist", "denylist", mode="before")
    @classmethod
    def _rules(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @field_validator("max_per_call_usd", "max_hourly_usd", "max_daily_usd", "max_monthly_usd", mode="before")
    @classmethod
    def _usd(cls, value: object) -> object:
        if value is None:
            return None
        parsed = parse_usd(value, "usd cap")
        return format(parsed.normalize(), "f")

    @property
    def usd_caps_active(self) -> bool:
        return any(
            cap is not None
            for cap in (self.max_per_call_usd, self.max_hourly_usd, self.max_daily_usd, self.max_monthly_usd)
        )

    def usd_cap_micro(self, name: str) -> int | None:
        value = getattr(self, name)
        return None if value is None else usd_to_micro(Decimal(value))

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @property
    def policy_hash(self) -> str:
        return "sha256:" + hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError("policy contains duplicate keys")
        result[key] = value
    return result


def _reject_constant(value: str) -> Any:
    raise PolicyError(f"policy contains non-finite number {value}")


def parse_policy(source: str | bytes | Mapping[str, Any]) -> GateKeeperPolicy:
    """Strictly parse and validate a policy manifest (fail-closed: any problem raises PolicyError)."""
    if isinstance(source, Mapping):
        data: Any = dict(source)
    else:
        if isinstance(source, bytes):
            if len(source) > MAX_POLICY_BYTES:
                raise PolicyError("policy is too large")
            try:
                text = source.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PolicyError("policy must be UTF-8") from exc
        elif isinstance(source, str):
            text = source
        else:
            raise PolicyError("policy must be JSON text or a mapping")
        if len(text.encode("utf-8")) > MAX_POLICY_BYTES:
            raise PolicyError("policy is too large")
        try:
            data = json.loads(
                text,
                parse_float=Decimal,
                parse_constant=_reject_constant,
                object_pairs_hook=_reject_duplicate_keys,
            )
        except PolicyError:
            raise
        except ValueError as exc:
            raise PolicyError("policy is not valid JSON") from exc
    if not isinstance(data, dict):
        raise PolicyError("policy must be a JSON object")
    data = _convert_decimals(data)
    try:
        return GateKeeperPolicy.model_validate(data)
    except ValidationError as exc:
        fields = sorted({".".join(str(p) for p in e.get("loc", ())) or "policy" for e in exc.errors()})
        raise PolicyError(f"policy validation failed for: {', '.join(fields)[:300]}") from exc


def _convert_decimals(value: Any) -> Any:
    """JSON floats arrive as Decimal; USD caps accept decimal strings, so render Decimals as strings for validation."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {k: _convert_decimals(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_convert_decimals(v) for v in value]
    return value


def load_policy_file(path: str | os.PathLike[str]) -> GateKeeperPolicy:
    file_path = Path(path)
    try:
        if not file_path.is_file():
            raise PolicyError("policy path is not a regular file")
        if file_path.stat().st_size > MAX_POLICY_BYTES:
            raise PolicyError("policy is too large")
        raw = file_path.read_bytes()
    except OSError as exc:
        raise PolicyError("policy file could not be read") from exc
    return parse_policy(raw)


def load_policy_from_env(environ: Mapping[str, str] | None = None) -> GateKeeperPolicy | None:
    """Load the policy from `GATEKEEPER_POLICY_PATH` if set; None when unset (v1 behaviour unchanged)."""
    env = os.environ if environ is None else environ
    raw = env.get(POLICY_PATH_ENV)
    if raw is None or raw.strip() == "":
        return None
    if raw != raw.strip():
        raise PolicyError("GATEKEEPER_POLICY_PATH must not contain surrounding whitespace")
    return load_policy_file(raw)
