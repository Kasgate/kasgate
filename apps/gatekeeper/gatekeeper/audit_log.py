"""GateKeeper v2 Phase 2 (GK-2.2): policy-bound audit receipts (L1 txid / ZK receipt binding)."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal

from gatekeeper.v2_store import SQLiteDatabase

Decision = Literal["allow", "deny"]
_ID_MAX = 256


class AuditError(RuntimeError):
    """Raised when an audit receipt cannot be read or written."""


class ReceiptNotFoundError(LookupError):
    """Raised when attaching settlement to an unknown receipt."""


class SettlementConflictError(ValueError):
    """Raised when a receipt already carries a different settlement binding."""


def _canonical(data: dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True)
class AuditReceipt:
    """Immutable record of one policy decision, optionally bound to a settlement (Kaspa L1 txid / ZK receipt id)."""

    receipt_id: str
    policy_hash: str | None
    session_key_id: str | None
    agent_id: str | None
    decision: Decision
    reason: str
    amount_sompi: int | None
    amount_micro_usd: int | None
    origin: str | None
    path: str | None
    merchant_id: str | None
    reservation_id: str | None
    txid: str | None
    zk_receipt_id: str | None
    decision_timestamp: float
    receipt_hash: str

    def decision_payload(self) -> dict[str, Any]:
        """Decision fields covered by receipt_hash (settlement links are stored separately and never alter it)."""
        return {
            "receipt_id": self.receipt_id,
            "policy_hash": self.policy_hash,
            "session_key_id": self.session_key_id,
            "agent_id": self.agent_id,
            "decision": self.decision,
            "reason": self.reason,
            "amount_sompi": self.amount_sompi,
            "amount_micro_usd": self.amount_micro_usd,
            "origin": self.origin,
            "path": self.path,
            "merchant_id": self.merchant_id,
            "reservation_id": self.reservation_id,
            "decision_timestamp": self.decision_timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.decision_payload()
        data.update({"txid": self.txid, "zk_receipt_id": self.zk_receipt_id, "receipt_hash": self.receipt_hash})
        return data


def compute_receipt_hash(payload: dict[str, Any]) -> str:
    return "sha256:" + hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def new_receipt(
    *,
    policy_hash: str | None,
    session_key_id: str | None,
    agent_id: str | None,
    decision: Decision,
    reason: str,
    amount_sompi: int | None,
    amount_micro_usd: int | None,
    origin: str | None,
    path: str | None,
    merchant_id: str | None,
    reservation_id: str | None,
    decision_timestamp: float,
) -> AuditReceipt:
    receipt = AuditReceipt(
        receipt_id="gar_" + uuid.uuid4().hex,
        policy_hash=policy_hash,
        session_key_id=session_key_id,
        agent_id=agent_id,
        decision=decision,
        reason=reason,
        amount_sompi=amount_sompi,
        amount_micro_usd=amount_micro_usd,
        origin=origin,
        path=path,
        merchant_id=merchant_id,
        reservation_id=reservation_id,
        txid=None,
        zk_receipt_id=None,
        decision_timestamp=decision_timestamp,
        receipt_hash="",
    )
    return replace(receipt, receipt_hash=compute_receipt_hash(receipt.decision_payload()))


def valid_settlement_id(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= _ID_MAX and value == value.strip() and value.isprintable()


def _merge_settlement(receipt: AuditReceipt, txid: str | None, zk_receipt_id: str | None) -> AuditReceipt:
    for name, new in (("txid", txid), ("zk_receipt_id", zk_receipt_id)):
        if new is not None and not valid_settlement_id(new):
            raise ValueError(f"{name} is invalid")
    if txid is None and zk_receipt_id is None:
        raise ValueError("txid or zk_receipt_id is required")
    if txid is not None and receipt.txid is not None and receipt.txid != txid:
        raise SettlementConflictError("receipt already bound to a different txid")
    if zk_receipt_id is not None and receipt.zk_receipt_id is not None and receipt.zk_receipt_id != zk_receipt_id:
        raise SettlementConflictError("receipt already bound to a different zk_receipt_id")
    return replace(
        receipt,
        txid=txid if txid is not None else receipt.txid,
        zk_receipt_id=zk_receipt_id if zk_receipt_id is not None else receipt.zk_receipt_id,
    )


def _matches(
    receipt: AuditReceipt,
    *,
    agent_id: str | None,
    session_key_id: str | None,
    decision: str | None,
    since: float | None,
) -> bool:
    if agent_id is not None and receipt.agent_id != agent_id:
        return False
    if session_key_id is not None and receipt.session_key_id != session_key_id:
        return False
    if decision is not None and receipt.decision != decision:
        return False
    return not (since is not None and receipt.decision_timestamp < since)


class InMemoryAuditLog:
    """Audit receipt log kept in process memory."""

    def __init__(self) -> None:
        self._receipts: dict[str, AuditReceipt] = {}
        self._by_reservation: dict[str, str] = {}

    def append(self, receipt: AuditReceipt) -> None:
        self._receipts[receipt.receipt_id] = receipt
        if receipt.reservation_id is not None and receipt.decision == "allow":
            self._by_reservation[receipt.reservation_id] = receipt.receipt_id

    def get(self, receipt_id: str) -> AuditReceipt | None:
        return self._receipts.get(receipt_id)

    def for_reservation(self, reservation_id: str) -> AuditReceipt | None:
        rid = self._by_reservation.get(reservation_id)
        return None if rid is None else self._receipts.get(rid)

    def query(
        self,
        *,
        agent_id: str | None = None,
        session_key_id: str | None = None,
        decision: str | None = None,
        since: float | None = None,
        limit: int = 100,
    ) -> list[AuditReceipt]:
        found = [
            r
            for r in self._receipts.values()
            if _matches(r, agent_id=agent_id, session_key_id=session_key_id, decision=decision, since=since)
        ]
        return found[-limit:] if limit > 0 else []

    def attach_settlement(
        self, receipt_id: str, *, txid: str | None = None, zk_receipt_id: str | None = None
    ) -> AuditReceipt:
        receipt = self._receipts.get(receipt_id)
        if receipt is None:
            raise ReceiptNotFoundError(receipt_id)
        updated = _merge_settlement(receipt, txid, zk_receipt_id)
        self._receipts[receipt_id] = updated
        return updated


class SQLiteAuditLog:
    """Audit receipt log persisted in the SQLite v2 store (survives restarts)."""

    def __init__(self, db: SQLiteDatabase) -> None:
        self.db = db

    @staticmethod
    def _row(row: Any) -> AuditReceipt:
        body: dict[str, Any] = json.loads(row["body"])
        return AuditReceipt(
            receipt_id=body["receipt_id"],
            policy_hash=body["policy_hash"],
            session_key_id=body["session_key_id"],
            agent_id=body["agent_id"],
            decision=body["decision"],
            reason=body["reason"],
            amount_sompi=body["amount_sompi"],
            amount_micro_usd=body["amount_micro_usd"],
            origin=body["origin"],
            path=body["path"],
            merchant_id=body["merchant_id"],
            reservation_id=body["reservation_id"],
            txid=row["txid"],
            zk_receipt_id=row["zk_receipt_id"],
            decision_timestamp=body["decision_timestamp"],
            receipt_hash=body["receipt_hash"],
        )

    def append(self, receipt: AuditReceipt) -> None:
        body = receipt.to_dict()
        self.db.transaction(
            [
                (
                    "INSERT INTO audit_receipts (receipt_id, decision_timestamp, agent_id, session_key_id, decision, "
                    "reservation_id, body) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        receipt.receipt_id,
                        receipt.decision_timestamp,
                        receipt.agent_id,
                        receipt.session_key_id,
                        receipt.decision,
                        receipt.reservation_id,
                        _canonical(body),
                    ),
                )
            ]
        )

    def get(self, receipt_id: str) -> AuditReceipt | None:
        rows = self.db.execute(
            "SELECT body, txid, zk_receipt_id FROM audit_receipts WHERE receipt_id = ?", (receipt_id,)
        )
        return self._row(rows[0]) if rows else None

    def for_reservation(self, reservation_id: str) -> AuditReceipt | None:
        rows = self.db.execute(
            "SELECT body, txid, zk_receipt_id FROM audit_receipts WHERE reservation_id = ? AND decision = 'allow' "
            "ORDER BY seq DESC LIMIT 1",
            (reservation_id,),
        )
        return self._row(rows[0]) if rows else None

    def query(
        self,
        *,
        agent_id: str | None = None,
        session_key_id: str | None = None,
        decision: str | None = None,
        since: float | None = None,
        limit: int = 100,
    ) -> list[AuditReceipt]:
        if limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (("agent_id", agent_id), ("session_key_id", session_key_id), ("decision", decision)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if since is not None:
            clauses.append("decision_timestamp >= ?")
            params.append(since)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute(
            f"SELECT body, txid, zk_receipt_id FROM audit_receipts{where} ORDER BY seq DESC LIMIT ?",  # noqa: S608
            (*params, limit),
        )
        return [self._row(r) for r in reversed(rows)]

    def attach_settlement(
        self, receipt_id: str, *, txid: str | None = None, zk_receipt_id: str | None = None
    ) -> AuditReceipt:
        with self.db.lock:
            receipt = self.get(receipt_id)
            if receipt is None:
                raise ReceiptNotFoundError(receipt_id)
            updated = _merge_settlement(receipt, txid, zk_receipt_id)
            self.db.transaction(
                [
                    (
                        "UPDATE audit_receipts SET txid = ?, zk_receipt_id = ? WHERE receipt_id = ?",
                        (updated.txid, updated.zk_receipt_id, receipt_id),
                    )
                ]
            )
            return updated
