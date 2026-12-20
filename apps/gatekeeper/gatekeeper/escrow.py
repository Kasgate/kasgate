"""GateKeeper v2 Phase 3 (GK-2.3): conditional hold-and-release escrow with a pluggable settlement adapter.

Escrow state machine (fail-closed):

    locked --audit pass----------------------------> released   (terminal)
    locked --audit fail--> disputed --refund------> refunded   (terminal)
    locked --timeout refund (now >= timeout_at)---> refunded   (terminal)

Terminal states never transition again. Every transition runs under one `asyncio.Lock`, so concurrent
release/refund races settle on at most one terminal transition.

Settlement is delegated to an `EscrowSettlementAdapter`. The default `SimulatedCovenantAdapter` is a deterministic,
non-custodial reference adapter: it derives contract/lock/release/refund references from the escrow parameters and
never holds keys or moves funds. It stands in for Kaspa L1 covenant primitives until those are finalized; an
`L1CovenantAdapter` implementing the same protocol can be plugged in without changing the state machine.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, Protocol, runtime_checkable

from gatekeeper.alerts import AlertDispatcher
from gatekeeper.circuit_breaker import KillSwitchRegistry
from gatekeeper.config import TN10_NETWORK, has_network_address_prefix, validate_network
from gatekeeper.disputes import DisputeEvidenceBundle, seal_dispute_bundle
from gatekeeper.policy import MAX_SOMPI, RouteRejected, canonical_origin, normalize_route
from gatekeeper.policy_engine import EvaluationRequest, PolicyEngine, ReservationNotFoundError
from gatekeeper.response_auditor import (
    ResponseAuditInput,
    ResponseAuditPolicy,
    ResponseAuditResult,
    audit_response,
    parse_audit_policy,
)
from gatekeeper.session_keys import SessionKeyStore
from gatekeeper.v2_store import LedgerError, SQLiteEscrowStore

ESCROW_STATES: tuple[str, ...] = ("locked", "released", "disputed", "refunded")
TERMINAL_STATES: frozenset[str] = frozenset({"released", "refunded"})
MAX_TIMEOUT_SECONDS = 30 * 86_400
DISPUTE_BREAKER_KIND = "dispute_audit_failed"
_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_ESCROW_ID_RE = re.compile(r"^esc_[0-9a-f]{32}$")
_DISPUTE_ID_RE = re.compile(r"^dsp_[0-9a-f]{32}$")


class EscrowError(Exception):
    """Escrow operation rejected. `status` is the HTTP status the API should return; `code` is stable."""

    def __init__(self, code: str, status: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


@runtime_checkable
class EscrowSettlementAdapter(Protocol):
    """Pluggable settlement backend. Implementations must be non-custodial and return deterministic tx references."""

    def lock_funds(self, escrow_id: str, buyer_address: str, merchant_address: str, amount_sompi: int) -> str: ...

    def release_to_merchant(self, escrow_id: str, lock_txid: str, merchant_address: str, amount_sompi: int) -> str: ...

    def refund_to_buyer(self, escrow_id: str, lock_txid: str, buyer_address: str, amount_sompi: int) -> str: ...


class SimulatedCovenantAdapter:
    """Deterministic non-custodial reference adapter (no keys, no funds moved).

    References are SHA-256 digests of the operation and its parameters, so replays of the same transition produce the
    same reference and independent verifiers can recompute them.
    """

    @staticmethod
    def _ref(kind: str, *parts: object) -> str:
        material = "|".join(["kasgate.escrow.simulated-covenant.v1", kind, *(str(p) for p in parts)])
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def lock_funds(self, escrow_id: str, buyer_address: str, merchant_address: str, amount_sompi: int) -> str:
        return self._ref("lock", escrow_id, buyer_address, merchant_address, amount_sompi)

    def release_to_merchant(self, escrow_id: str, lock_txid: str, merchant_address: str, amount_sompi: int) -> str:
        return self._ref("release", escrow_id, lock_txid, merchant_address, amount_sompi)

    def refund_to_buyer(self, escrow_id: str, lock_txid: str, buyer_address: str, amount_sompi: int) -> str:
        return self._ref("refund", escrow_id, lock_txid, buyer_address, amount_sompi)


# Interface placeholder for the Kaspa L1 covenant-backed adapter once mainnet covenant primitives are finalized.
L1CovenantAdapter = EscrowSettlementAdapter


@dataclass(frozen=True)
class EscrowRecord:
    escrow_id: str
    policy_hash: str
    session_key_id: str | None
    agent_id: str | None
    origin: str | None
    path: str
    merchant_id: str | None
    buyer_address: str
    merchant_address: str
    amount_sompi: int
    timeout_at: float
    audit_policy: ResponseAuditPolicy
    state: str
    lock_txid: str
    release_txid: str | None = None
    refund_txid: str | None = None
    dispute_id: str | None = None
    reservation_id: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    audit_result: ResponseAuditResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "escrow_id": self.escrow_id,
            "policy_hash": self.policy_hash,
            "session_key_id": self.session_key_id,
            "agent_id": self.agent_id,
            "origin": self.origin,
            "path": self.path,
            "merchant_id": self.merchant_id,
            "buyer_address": self.buyer_address,
            "merchant_address": self.merchant_address,
            "amount_sompi": self.amount_sompi,
            "timeout_at": self.timeout_at,
            "audit_policy": self.audit_policy.model_dump(mode="json"),
            "state": self.state,
            "lock_txid": self.lock_txid,
            "release_txid": self.release_txid,
            "refund_txid": self.refund_txid,
            "dispute_id": self.dispute_id,
            "reservation_id": self.reservation_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "audit_result": None if self.audit_result is None else self.audit_result.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EscrowRecord:
        def opt(name: str) -> str | None:
            value = data.get(name)
            return None if value is None else str(value)

        state = str(data["state"])
        if state not in ESCROW_STATES:
            raise ValueError("unknown escrow state")
        audit = data.get("audit_result")
        return cls(
            escrow_id=str(data["escrow_id"]),
            policy_hash=str(data["policy_hash"]),
            session_key_id=opt("session_key_id"),
            agent_id=opt("agent_id"),
            origin=opt("origin"),
            path=str(data["path"]),
            merchant_id=opt("merchant_id"),
            buyer_address=str(data["buyer_address"]),
            merchant_address=str(data["merchant_address"]),
            amount_sompi=int(data["amount_sompi"]),
            timeout_at=float(data["timeout_at"]),
            audit_policy=parse_audit_policy(data["audit_policy"]),
            state=state,
            lock_txid=str(data["lock_txid"]),
            release_txid=opt("release_txid"),
            refund_txid=opt("refund_txid"),
            dispute_id=opt("dispute_id"),
            reservation_id=opt("reservation_id"),
            created_at=float(data["created_at"]),
            updated_at=float(data["updated_at"]),
            audit_result=None if audit is None else ResponseAuditResult.from_dict(audit),
        )


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value))


def _valid_address(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 128
        and value == value.strip()
        and all(0x21 <= ord(ch) < 0x7F for ch in value)
    )


class EscrowManager:
    """Conditional escrow registry with audited release, dispute triggers and timeout refunds."""

    def __init__(
        self,
        *,
        policy_hash: str,
        session_keys: SessionKeyStore,
        kill_switches: KillSwitchRegistry,
        alerts: AlertDispatcher | None = None,
        adapter: EscrowSettlementAdapter | None = None,
        backend: SQLiteEscrowStore | None = None,
        signing_secret: str | None = None,
        clock: Callable[[], float] | None = None,
        policy_engine: PolicyEngine | None = None,
        network: str = TN10_NETWORK,
    ) -> None:
        self.network = validate_network(network)
        self.policy_engine = policy_engine
        self.policy_hash = policy_hash
        self.session_keys = session_keys
        self.kill_switches = kill_switches
        self.alerts = alerts
        self.adapter: EscrowSettlementAdapter = adapter if adapter is not None else SimulatedCovenantAdapter()
        self.backend = backend
        self.signing_secret = signing_secret
        self.clock = clock or time.time
        self._lock = asyncio.Lock()
        self._escrows: dict[str, EscrowRecord] = {}
        self._disputes: dict[str, DisputeEvidenceBundle] = {}
        if backend is not None:
            try:
                for row in backend.load_escrows():
                    rec = EscrowRecord.from_dict(row)
                    self._escrows[rec.escrow_id] = rec
                for row in backend.load_disputes():
                    bundle = DisputeEvidenceBundle.from_dict(row)
                    self._disputes[bundle.dispute_id] = bundle
            except (KeyError, TypeError, ValueError) as exc:
                raise LedgerError("escrow store contents are invalid") from exc
            # Re-apply origin pauses for open disputes (automated breaker trips are otherwise in-memory only).
            for bundle in self._disputes.values():
                rec_opt = self._escrows.get(bundle.escrow_id)
                if rec_opt is not None and rec_opt.state == "disputed" and bundle.origin is not None:
                    self.kill_switches.trip_origin_dispute(bundle.origin, bundle.dispute_id)

    def now(self) -> float:
        return float(self.clock())

    # -- helpers -------------------------------------------------------------------------------------------------------

    def _get_locked(self, escrow_id: object) -> EscrowRecord:
        if not isinstance(escrow_id, str) or escrow_id not in self._escrows:
            raise EscrowError("escrow_not_found", 404)
        return self._escrows[escrow_id]

    def _persist_locked(self, rec: EscrowRecord, bundle: DisputeEvidenceBundle | None = None) -> None:
        if self.backend is not None:
            if bundle is not None:
                self.backend.save_dispute(rec.to_dict(), bundle.to_dict())
            else:
                self.backend.save_escrow(rec.to_dict())
        self._escrows[rec.escrow_id] = rec
        if bundle is not None:
            self._disputes[bundle.dispute_id] = bundle

    def _alert(self, event_type: str, **details: Any) -> None:
        if self.alerts is None:
            return
        try:
            self.alerts.emit(event_type, self.policy_hash, **details)
        except Exception:  # noqa: BLE001 - alerting never affects escrow state
            return

    def _check_session_key_locked(
        self, session_key_id: str, agent_id: str | None, origin: str | None, merchant_id: str | None
    ) -> tuple[str, str | None]:
        """Return (bound agent_id, denial code). Mirrors Phase 2 authoritative agent binding."""
        keys = self.session_keys
        bound = keys.agent_id_locked(session_key_id)
        if bound is None:
            return "", "session_key_unknown"
        key = keys.record_locked(session_key_id)
        if key is None:
            return bound, "session_key_unknown"
        if key.revoked:
            return bound, "session_key_revoked"
        if keys.now() >= key.expires_at:
            return bound, "session_key_expired"
        if key.policy_hash != self.policy_hash:
            return bound, "session_key_policy_mismatch"
        if agent_id is not None and agent_id != bound:
            return bound, "session_key_agent_mismatch"
        if key.allowed_origins and (origin is None or origin not in key.allowed_origins):
            return bound, "session_key_origin_not_allowed"
        if key.allowed_merchants and (merchant_id is None or merchant_id not in key.allowed_merchants):
            return bound, "session_key_merchant_not_allowed"
        return bound, None

    # -- lock ----------------------------------------------------------------------------------------------------------

    async def lock(
        self,
        *,
        amount_sompi: object,
        buyer_address: object,
        merchant_address: object,
        timeout_seconds: object,
        audit_policy: ResponseAuditPolicy | Mapping[str, Any] | None = None,
        origin: object = None,
        path: object = "/",
        merchant_id: object = None,
        session_key_id: object = None,
        agent_id: object = None,
        kas_usd_price: object = None,
        quoted_at: object = None,
        expected_usd: object = None,
    ) -> EscrowRecord:
        if isinstance(amount_sompi, bool) or not isinstance(amount_sompi, int) or not 0 < amount_sompi <= MAX_SOMPI:
            raise EscrowError("invalid_amount", 422)
        if not _valid_address(buyer_address) or not _valid_address(merchant_address):
            raise EscrowError("invalid_address", 422)
        if not has_network_address_prefix(buyer_address, self.network) or not has_network_address_prefix(
            merchant_address, self.network
        ):
            # Fail closed: both parties must carry the address prefix paired with the configured network.
            raise EscrowError("network_address_mismatch", 422)
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise EscrowError("invalid_timeout", 422)
        canon_origin: str | None = None
        if origin is not None:
            try:
                canon_origin = canonical_origin(origin) if isinstance(origin, str) else None
            except RouteRejected:
                canon_origin = None
            if canon_origin is None:
                raise EscrowError("invalid_origin", 422)
        try:
            route = normalize_route(path)
        except RouteRejected:
            raise EscrowError("invalid_path", 422) from None
        if merchant_id is not None and not _valid_id(merchant_id):
            raise EscrowError("invalid_merchant_id", 422)
        if session_key_id is not None and not _valid_id(session_key_id):
            raise EscrowError("invalid_session_key_id", 422)
        if agent_id is not None and not _valid_id(agent_id):
            raise EscrowError("invalid_agent_id", 422)
        if session_key_id is None and agent_id is None:
            raise EscrowError("agent_identity_required", 422)
        if audit_policy is None:
            ap = ResponseAuditPolicy()
        elif isinstance(audit_policy, ResponseAuditPolicy):
            ap = audit_policy
        else:
            try:
                ap = parse_audit_policy(audit_policy)
            except ValueError as exc:
                raise EscrowError("invalid_audit_policy", 422) from exc

        engine = self.policy_engine
        if engine is None:
            raise EscrowError("policy_engine_unavailable", 503)
        async with self._lock:
            resolved_agent: str | None = agent_id if isinstance(agent_id, str) else None
            skid = session_key_id if isinstance(session_key_id, str) else None
            # Every spend control (denylist/allowlist, caps, session-key budget, kill switches, breakers) is enforced
            # by the policy engine, which also atomically reserves the amount against the spend windows.
            decision = await engine.evaluate(
                EvaluationRequest(
                    amount_sompi=int(amount_sompi),
                    origin=canon_origin,
                    path=route,
                    merchant_id=merchant_id,
                    challenge_recipient=str(merchant_address),
                    expected_recipient=str(merchant_address),
                    session_key_id=skid,
                    agent_id=resolved_agent,
                    kas_usd_price=kas_usd_price,
                    quoted_at=quoted_at,
                    expected_usd=expected_usd,
                ),
                reserve=True,
            )
            if not decision.allowed:
                status = 403
                if decision.reason in {"ledger_unavailable", "audit_unavailable", "kill_switch_unavailable"}:
                    status = 503
                raise EscrowError(decision.reason, status)
            reservation_id = decision.reservation_id
            if skid is not None:
                async with self.session_keys.lock:
                    bound = self.session_keys.agent_id_locked(skid)
                if bound is not None:
                    resolved_agent = bound
            now = self.now()
            escrow_id = "esc_" + secrets.token_hex(16)
            try:
                lock_txid = self.adapter.lock_funds(
                    escrow_id, str(buyer_address), str(merchant_address), int(amount_sompi)
                )
                if not isinstance(lock_txid, str) or not lock_txid:
                    raise EscrowError("escrow_adapter_error", 503)
            except BaseException:
                await self._finalize_reservation(reservation_id, "released")
                raise
            rec = EscrowRecord(
                escrow_id=escrow_id,
                policy_hash=self.policy_hash,
                session_key_id=skid,
                agent_id=resolved_agent,
                origin=canon_origin,
                path=route,
                merchant_id=merchant_id if isinstance(merchant_id, str) else None,
                buyer_address=str(buyer_address),
                merchant_address=str(merchant_address),
                amount_sompi=int(amount_sompi),
                timeout_at=now + timeout_seconds,
                audit_policy=ap,
                state="locked",
                lock_txid=lock_txid,
                reservation_id=reservation_id,
                created_at=now,
                updated_at=now,
            )
            try:
                self._persist_locked(rec)
            except BaseException:
                await self._finalize_reservation(reservation_id, "released")
                raise
            return rec

    async def _finalize_reservation(self, reservation_id: str | None, target: str, txid: str | None = None) -> None:
        """Commit or release the linked spend reservation; already-finalised reservations are a no-op."""
        if reservation_id is None or self.policy_engine is None:
            return
        try:
            if target == "committed":
                await self.policy_engine.commit(reservation_id, txid=txid)
            else:
                await self.policy_engine.release(reservation_id)
        except ReservationNotFoundError:
            return

    # -- reads ---------------------------------------------------------------------------------------------------------

    async def get(self, escrow_id: str) -> EscrowRecord:
        async with self._lock:
            return self._get_locked(escrow_id)

    async def list_escrows(
        self,
        *,
        state: str | None = None,
        agent_id: str | None = None,
        origin: str | None = None,
        limit: int = 100,
    ) -> list[EscrowRecord]:
        canon = canonical_origin(origin) if origin is not None else None
        async with self._lock:
            rows = [
                r
                for r in self._escrows.values()
                if (state is None or r.state == state)
                and (agent_id is None or r.agent_id == agent_id)
                and (canon is None or r.origin == canon)
            ]
        rows.sort(key=lambda r: (r.created_at, r.escrow_id))
        return rows[:limit]

    async def get_dispute(self, dispute_id: str) -> DisputeEvidenceBundle:
        async with self._lock:
            if dispute_id not in self._disputes:
                raise EscrowError("dispute_not_found", 404)
            return self._disputes[dispute_id]

    async def list_disputes(
        self, *, escrow_id: str | None = None, origin: str | None = None, limit: int = 100
    ) -> list[DisputeEvidenceBundle]:
        canon = canonical_origin(origin) if origin is not None else None
        async with self._lock:
            rows = [
                b
                for b in self._disputes.values()
                if (escrow_id is None or b.escrow_id == escrow_id) and (canon is None or b.origin == canon)
            ]
        rows.sort(key=lambda b: (b.created_at, b.dispute_id))
        return rows[:limit]

    # -- audited release / dispute -------------------------------------------------------------------------------------

    async def release_after_audit(
        self, escrow_id: str, audit_input: ResponseAuditInput | Mapping[str, Any]
    ) -> tuple[EscrowRecord, ResponseAuditResult, DisputeEvidenceBundle | None]:
        async with self._lock:
            rec = self._get_locked(escrow_id)
            if rec.state in TERMINAL_STATES:
                raise EscrowError("escrow_terminal")
            if rec.state == "disputed":
                raise EscrowError("escrow_disputed")
            now = self.now()
            if now >= rec.timeout_at:
                raise EscrowError("escrow_expired")
            result = audit_response(rec.audit_policy, audit_input, clock=lambda: now)
            if result.passed:
                txid = self.adapter.release_to_merchant(
                    rec.escrow_id, rec.lock_txid, rec.merchant_address, rec.amount_sompi
                )
                if not isinstance(txid, str) or not txid:
                    raise EscrowError("escrow_adapter_error", 503)
                updated = replace(rec, state="released", release_txid=txid, updated_at=now, audit_result=result)
                # Finalise the spend reservation first: if persisting the escrow then fails, a retry re-runs the
                # release and treats the already-committed reservation as a no-op.
                await self._finalize_reservation(rec.reservation_id, "committed", txid)
                self._persist_locked(updated)
                return updated, result, None

            dispute_id = "dsp_" + hashlib.sha256(f"dispute|{rec.escrow_id}|{rec.lock_txid}".encode()).hexdigest()[:32]
            bundle = seal_dispute_bundle(
                DisputeEvidenceBundle(
                    dispute_id=dispute_id,
                    escrow_id=rec.escrow_id,
                    policy_hash=rec.policy_hash,
                    session_key_id=rec.session_key_id,
                    agent_id=rec.agent_id,
                    origin=rec.origin,
                    path=rec.path,
                    merchant_id=rec.merchant_id,
                    amount_sompi=rec.amount_sompi,
                    failure_reasons=result.failures,
                    audit_result=result,
                    created_at=now,
                ),
                self.signing_secret,
            )
            updated = replace(rec, state="disputed", dispute_id=dispute_id, updated_at=now, audit_result=result)
            # Pause spend to the failing origin BEFORE the dispute is observable, so later evaluations are blocked.
            if rec.origin is not None:
                self.kill_switches.trip_origin_dispute(rec.origin, dispute_id)
            self._persist_locked(updated, bundle)
            self._alert(
                "dispute_triggered",
                dispute_id=dispute_id,
                escrow_id=rec.escrow_id,
                origin=rec.origin,
                agent_id=rec.agent_id,
                failure_reasons=list(result.failures),
                amount_sompi=rec.amount_sompi,
            )
            return updated, result, bundle

    # -- refunds -------------------------------------------------------------------------------------------------------

    async def refund_on_timeout(self, escrow_id: str) -> EscrowRecord:
        """Refund the buyer: locked escrows only at/after `timeout_at`; disputed escrows at any time."""
        async with self._lock:
            rec = self._get_locked(escrow_id)
            if rec.state in TERMINAL_STATES:
                raise EscrowError("escrow_terminal")
            now = self.now()
            if rec.state == "locked" and now < rec.timeout_at:
                raise EscrowError("escrow_not_expired")
            txid = self.adapter.refund_to_buyer(rec.escrow_id, rec.lock_txid, rec.buyer_address, rec.amount_sompi)
            if not isinstance(txid, str) or not txid:
                raise EscrowError("escrow_adapter_error", 503)
            updated = replace(rec, state="refunded", refund_txid=txid, updated_at=now)
            await self._finalize_reservation(rec.reservation_id, "released")
            self._persist_locked(updated)
            return updated


def valid_escrow_id(value: object) -> bool:
    return isinstance(value, str) and bool(_ESCROW_ID_RE.fullmatch(value))


def valid_dispute_id(value: object) -> bool:
    return isinstance(value, str) and bool(_DISPUTE_ID_RE.fullmatch(value))
