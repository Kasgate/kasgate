"""GateKeeper v2 Phase 3 (GK-2.3): automated response auditing against policy-defined assertions (pure, fail-closed)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_BODY_BYTES = 65_536


def _reject_nonstandard_json(constant: str) -> Any:
    raise ValueError(f"non-standard JSON constant {constant}")


FAILURE_ORDER: tuple[str, ...] = (
    "upstream_timeout",
    "non_2xx_status",
    "empty_payload",
    "invalid_json",
    "missing_json_keys",
    "content_hash_mismatch",
    "latency_sla_exceeded",
    "signature_invalid",
    "malformed_input",
)


def _list_to_tuple(value: object) -> object:
    """JSON arrays are the wire form of tuples; element types stay strictly validated."""
    return tuple(value) if isinstance(value, list) else value


class ResponseAuditPolicy(BaseModel):
    """Assertions an upstream response must satisfy before an escrow is released to the merchant."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    require_2xx: StrictBool = True
    allowed_statuses: Annotated[
        tuple[Annotated[StrictInt, Field(ge=100, le=599)], ...] | None, BeforeValidator(_list_to_tuple)
    ] = None
    require_non_empty: StrictBool = True
    require_json: StrictBool = False
    required_json_keys: Annotated[
        tuple[Annotated[StrictStr, Field(min_length=1, max_length=256)], ...], BeforeValidator(_list_to_tuple)
    ] = ()
    expected_content_sha256: StrictStr | None = None
    max_latency_ms: Annotated[StrictInt, Field(gt=0, le=86_400_000)] | None = None
    require_signature_valid: StrictBool = False

    @field_validator("allowed_statuses")
    @classmethod
    def _statuses(cls, value: tuple[int, ...] | None) -> tuple[int, ...] | None:
        if value is not None and (not value or len(set(value)) != len(value)):
            raise ValueError("allowed_statuses must be a non-empty list of distinct status codes")
        return value

    @field_validator("expected_content_sha256")
    @classmethod
    def _sha(cls, value: str | None) -> str | None:
        if value is not None and not _SHA256_RE.fullmatch(value):
            raise ValueError("expected_content_sha256 must be lowercase 64-hex")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> ResponseAuditPolicy:
        outside = self.allowed_statuses is not None and any(not 200 <= s < 300 for s in self.allowed_statuses)
        if outside and self.require_2xx:
            raise ValueError("allowed_statuses outside 2xx requires require_2xx=false")
        return self


@dataclass(frozen=True)
class ResponseAuditInput:
    """Observed upstream response. Supply the body as bytes, text, or base64 (at most one), or as sha256 + length."""

    status_code: object = None
    body_bytes: object = None
    body_text: object = None
    body_base64: object = None
    body_sha256: object = None
    body_length: object = None
    latency_ms: object = None
    signature_valid: object = None
    timed_out: object = False

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ResponseAuditInput:
        known = set(cls.__dataclass_fields__)
        if any(k not in known for k in data):
            return cls(status_code=object())  # unknown fields -> malformed -> fail closed
        return cls(**dict(data))


@dataclass(frozen=True)
class ResponseAuditResult:
    passed: bool
    failures: tuple[str, ...]
    observed_sha256: str
    observed_bytes: int
    latency_ms: int | None
    audited_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "failures": list(self.failures),
            "observed_sha256": self.observed_sha256,
            "observed_bytes": self.observed_bytes,
            "latency_ms": self.latency_ms,
            "audited_at": self.audited_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ResponseAuditResult:
        lat = data.get("latency_ms")
        return cls(
            passed=bool(data["passed"]),
            failures=tuple(str(f) for f in data["failures"]),
            observed_sha256=str(data["observed_sha256"]),
            observed_bytes=int(data["observed_bytes"]),
            latency_ms=None if lat is None else int(lat),
            audited_at=float(data["audited_at"]),
        )


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _resolve_body(resp: ResponseAuditInput) -> tuple[bytes | None, str | None, int | None, bool]:
    """Return (raw_body or None, sha256 or None, length or None, malformed)."""
    supplied = [v for v in (resp.body_bytes, resp.body_text, resp.body_base64) if v is not None]
    raw: bytes | None = None
    malformed = len(supplied) > 1
    if resp.body_bytes is not None:
        if isinstance(resp.body_bytes, bytes):
            raw = resp.body_bytes
        else:
            malformed = True
    elif resp.body_text is not None:
        if isinstance(resp.body_text, str):
            try:
                raw = resp.body_text.encode("utf-8")
            except UnicodeEncodeError:
                malformed = True
        else:
            malformed = True
    elif resp.body_base64 is not None:
        if isinstance(resp.body_base64, str):
            try:
                raw = base64.b64decode(resp.body_base64, validate=True)
            except (binascii.Error, ValueError):
                malformed = True
        else:
            malformed = True
    digest: str | None = None
    length: int | None = None
    if raw is not None:
        if len(raw) > MAX_BODY_BYTES:
            malformed = True
        digest, length = hashlib.sha256(raw).hexdigest(), len(raw)
    if resp.body_sha256 is not None:
        if isinstance(resp.body_sha256, str) and _SHA256_RE.fullmatch(resp.body_sha256):
            if digest is not None and digest != resp.body_sha256:
                malformed = True
            digest = resp.body_sha256
        else:
            malformed = True
    if resp.body_length is not None:
        bl = resp.body_length
        if _is_int(bl) and 0 <= int(bl) <= MAX_BODY_BYTES:  # type: ignore[call-overload]
            if length is not None and length != bl:
                malformed = True
            length = int(bl)  # type: ignore[call-overload]
        else:
            malformed = True
    if raw is None and digest is None and length is None:
        raw, digest, length = b"", hashlib.sha256(b"").hexdigest(), 0
    return raw, digest, length, malformed


def audit_response(
    policy: ResponseAuditPolicy,
    response: ResponseAuditInput | Mapping[str, Any],
    *,
    clock: Callable[[], float] | None = None,
) -> ResponseAuditResult:
    """Deterministically evaluate ``response`` against ``policy``. Any malformed input fails closed."""
    now = float((clock or time.time)())
    failures: set[str] = set()
    if not isinstance(policy, ResponseAuditPolicy):
        failures.add("malformed_input")
        policy = ResponseAuditPolicy()
    resp: ResponseAuditInput
    if isinstance(response, Mapping):
        resp = ResponseAuditInput.from_mapping(response)
    elif isinstance(response, ResponseAuditInput):
        resp = response
    else:
        resp = ResponseAuditInput()
        failures.add("malformed_input")

    raw, digest, length, malformed = _resolve_body(resp)
    if malformed:
        failures.add("malformed_input")

    timed_out = resp.timed_out
    if not isinstance(timed_out, bool):
        failures.add("malformed_input")
        timed_out = True
    if timed_out:
        failures.add("upstream_timeout")

    status = resp.status_code
    status_ok = _is_int(status) and 100 <= int(status) <= 599  # type: ignore[call-overload]
    if status is not None and not status_ok:
        failures.add("malformed_input")
    if not timed_out:
        if status is None or not status_ok:
            failures.add("non_2xx_status")
        else:
            code = int(status)  # type: ignore[call-overload]
            if policy.allowed_statuses is not None:
                if code not in policy.allowed_statuses:
                    failures.add("non_2xx_status")
            elif policy.require_2xx and not 200 <= code < 300:
                failures.add("non_2xx_status")

    if policy.require_non_empty and (length is None or length == 0):
        failures.add("empty_payload")

    parsed: Any = None
    parsed_ok = False
    if policy.require_json or policy.required_json_keys:
        if raw is None:
            failures.add("invalid_json")
        else:
            try:
                parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonstandard_json)
                parsed_ok = True
            except (UnicodeDecodeError, ValueError, RecursionError):
                failures.add("invalid_json")
        if policy.required_json_keys and (
            not parsed_ok or not isinstance(parsed, dict) or any(k not in parsed for k in policy.required_json_keys)
        ):
            failures.add("missing_json_keys")

    if policy.expected_content_sha256 is not None and digest != policy.expected_content_sha256:
        failures.add("content_hash_mismatch")

    latency = resp.latency_ms
    latency_out: int | None = None
    if latency is not None and _is_int(latency) and int(latency) >= 0:  # type: ignore[call-overload]
        latency_out = int(latency)  # type: ignore[call-overload]
    elif latency is not None:
        failures.add("malformed_input")
    if policy.max_latency_ms is not None and (latency_out is None or latency_out > policy.max_latency_ms):
        failures.add("latency_sla_exceeded")

    sig = resp.signature_valid
    if sig is not None and not isinstance(sig, bool):
        failures.add("malformed_input")
        sig = None
    if policy.require_signature_valid and sig is not True:
        failures.add("signature_invalid")

    ordered = tuple(code for code in FAILURE_ORDER if code in failures)
    return ResponseAuditResult(
        passed=not ordered,
        failures=ordered,
        observed_sha256=digest or "",
        observed_bytes=length if length is not None else 0,
        latency_ms=latency_out,
        audited_at=now,
    )


def parse_audit_policy(data: object) -> ResponseAuditPolicy:
    """Validate an audit policy from JSON text or a mapping (JSON arrays accepted for tuples). Raises ValueError."""
    try:
        if isinstance(data, ResponseAuditPolicy):
            return data
        if isinstance(data, str | bytes):
            return ResponseAuditPolicy.model_validate_json(data)
        if isinstance(data, Mapping):
            return ResponseAuditPolicy.model_validate_json(json.dumps(dict(data)))
    except (ValidationError, TypeError, ValueError) as exc:
        raise ValueError("invalid response audit policy") from exc
    raise ValueError("invalid response audit policy")
