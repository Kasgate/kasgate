"""GateKeeper v2 Phase 3 (GK-2.3): signed dispute evidence bundles emitted when an upstream response fails audit.

Bundle integrity:
- `bundle_hash` is `sha256:` + hex SHA-256 of the canonical compact JSON (sorted keys, no whitespace) of every
  bundle field except `bundle_hash` and `signature`.
- `signature` is `hmac-sha256:<hex>` (HMAC-SHA256 keyed with `GATEKEEPER_DISPUTE_SIGNING_SECRET` over the
  `bundle_hash` string) when a signing secret is configured; otherwise it is the `bundle_hash` itself
  (`sha256:<hex>`), an unkeyed content digest that detects accidental corruption or tampering by parties that do not
  recompute it, but does not authenticate the issuer. `verify_dispute_bundle` checks both in constant time.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from gatekeeper.response_auditor import ResponseAuditResult

_SHA_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HMAC_RE = re.compile(r"^hmac-sha256:[0-9a-f]{64}$")
MIN_SIGNING_SECRET_CHARS = 32


def canonical_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True)
class DisputeEvidenceBundle:
    dispute_id: str
    escrow_id: str
    policy_hash: str
    session_key_id: str | None
    agent_id: str | None
    origin: str | None
    path: str
    merchant_id: str | None
    amount_sompi: int
    failure_reasons: tuple[str, ...]
    audit_result: ResponseAuditResult
    created_at: float
    bundle_hash: str = ""
    signature: str = ""

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "dispute_id": self.dispute_id,
            "escrow_id": self.escrow_id,
            "policy_hash": self.policy_hash,
            "session_key_id": self.session_key_id,
            "agent_id": self.agent_id,
            "origin": self.origin,
            "path": self.path,
            "merchant_id": self.merchant_id,
            "amount_sompi": self.amount_sompi,
            "failure_reasons": list(self.failure_reasons),
            "audit_result": self.audit_result.to_dict(),
            "created_at": self.created_at,
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.unsigned_payload(), "bundle_hash": self.bundle_hash, "signature": self.signature}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DisputeEvidenceBundle:
        return cls(
            dispute_id=str(data["dispute_id"]),
            escrow_id=str(data["escrow_id"]),
            policy_hash=str(data["policy_hash"]),
            session_key_id=None if data.get("session_key_id") is None else str(data["session_key_id"]),
            agent_id=None if data.get("agent_id") is None else str(data["agent_id"]),
            origin=None if data.get("origin") is None else str(data["origin"]),
            path=str(data["path"]),
            merchant_id=None if data.get("merchant_id") is None else str(data["merchant_id"]),
            amount_sompi=int(data["amount_sompi"]),
            failure_reasons=tuple(str(f) for f in data["failure_reasons"]),
            audit_result=ResponseAuditResult.from_dict(data["audit_result"]),
            created_at=float(data["created_at"]),
            bundle_hash=str(data.get("bundle_hash", "")),
            signature=str(data.get("signature", "")),
        )


def compute_bundle_hash(bundle: DisputeEvidenceBundle) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(bundle.unsigned_payload()).encode("utf-8")).hexdigest()


def _sign(bundle_hash: str, secret: str | bytes | None) -> str:
    if secret is None:
        return bundle_hash
    key = secret.encode("utf-8") if isinstance(secret, str) else secret
    return "hmac-sha256:" + hmac.new(key, bundle_hash.encode("ascii"), hashlib.sha256).hexdigest()


def seal_dispute_bundle(bundle: DisputeEvidenceBundle, secret: str | bytes | None = None) -> DisputeEvidenceBundle:
    """Return the bundle with its deterministic `bundle_hash` and `signature` filled in."""
    digest = compute_bundle_hash(bundle)
    return replace(bundle, bundle_hash=digest, signature=_sign(digest, secret))


def _coerce(bundle: DisputeEvidenceBundle | Mapping[str, Any]) -> DisputeEvidenceBundle | None:
    if isinstance(bundle, DisputeEvidenceBundle):
        return bundle
    if isinstance(bundle, Mapping):
        try:
            return DisputeEvidenceBundle.from_dict(bundle)
        except (KeyError, TypeError, ValueError):
            return None
    return None


def verify_dispute_bundle(bundle: DisputeEvidenceBundle | Mapping[str, Any], secret: str | bytes | None = None) -> bool:
    """Constant-time verification of a dispute bundle's hash and signature. Never raises; malformed input is False."""
    b = _coerce(bundle)
    if b is None or not isinstance(b.bundle_hash, str) or not isinstance(b.signature, str):
        return False
    try:
        expected_hash = compute_bundle_hash(b)
    except (TypeError, ValueError):
        return False
    if not _SHA_RE.fullmatch(b.bundle_hash) or not hmac.compare_digest(expected_hash, b.bundle_hash):
        return False
    if b.signature.startswith("hmac-sha256:"):
        if secret is None or not _HMAC_RE.fullmatch(b.signature):
            return False
        return hmac.compare_digest(_sign(b.bundle_hash, secret), b.signature)
    if secret is not None:
        return False  # a signing secret is configured, so unkeyed bundles are not accepted
    return bool(_SHA_RE.fullmatch(b.signature)) and hmac.compare_digest(b.bundle_hash, b.signature)
