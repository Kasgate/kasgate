"""Public, read-only feed of settled KasGate Pay payments for public indexers and visualizers.

`GET /v1/public/feed` lists settled, non-demo KasGate Pay orders (direct KAS and live stablecoin rails) that are
recorded in `pay_orders`, newest first, or oldest first from a `since` timestamp so a poller can walk forward.

Privacy: every item carries exactly six public fields (`txid`, `rail`, `timestamp`, `amount_sompi`,
`settlement_asset`, `settlement_network`). No merchant, session, receipt, order, invoice, address, item or swap
provider field is read into the response, and the opaque pagination cursor encodes only (`settled_at`, `txid`).
"""

import base64
import binascii
import json
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import get_settings
from app.deps import get_sessionmaker
from app.models import PayOrder
from app.security import RateLimit, limit_by_ip

PUBLIC_FEED_PATH: Final = "/v1/public/feed"
CACHE_CONTROL: Final = "public, max-age=5"
DEFAULT_LIMIT: Final = 50
MAX_LIMIT: Final = 100
MAX_CURSOR_LENGTH: Final = 256

# Public read, per client IP: its own bucket, sized like the public receipt lookup limit.
RATE_LIMIT_PUBLIC_FEED = RateLimit("public_feed", "rl_receipt_lookup_per_minute", 60)

_TXID_RE: Final = re.compile(r"^[0-9a-f]{64}$")
# ISO-8601 date-time with an explicit zone ('Z' or +HH:MM / +HHMM); naive values are rejected as ambiguous.
_SINCE_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:[Zz]|[+-]\d{2}:?\d{2})$")
_CURSOR_KEYS: Final = frozenset({"settled_at", "txid"})

router = APIRouter(tags=["public"])


class PublicFeedError(Exception):
    def __init__(self, status_code: int, error: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code,
            content={"error": self.error, "message": self.message},
            headers={"Cache-Control": "no-store"},
        )


def _utc_z(value: datetime, *, microseconds: bool = False) -> str:
    value = value.astimezone(UTC)
    if microseconds:
        return value.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    millis = value.microsecond // 1000
    if value.microsecond % 1000:
        return value.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis:03d}Z"


def parse_since(raw: str | None) -> datetime | None:
    if raw is None:
        return None
    text = raw.strip()
    if not _SINCE_RE.match(text):
        raise PublicFeedError(
            422, "invalid_since", "since must be an ISO-8601 UTC timestamp with a zone, e.g. 2026-12-19T08:07:26.335Z"
        )
    normalized = text.replace(" ", "T").replace("t", "T")
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(normalized).astimezone(UTC)
    except ValueError:
        raise PublicFeedError(422, "invalid_since", "since is not a valid timestamp") from None


def encode_cursor(settled_at: datetime, txid: str) -> str:
    payload = json.dumps(
        {"settled_at": _utc_z(settled_at, microseconds=True), "txid": txid}, separators=(",", ":"), sort_keys=True
    )
    return base64.urlsafe_b64encode(payload.encode("ascii")).decode("ascii").rstrip("=")


def decode_cursor(raw: str | None) -> tuple[datetime, str] | None:
    if raw is None:
        return None
    invalid = PublicFeedError(422, "invalid_cursor", "cursor is not a valid feed cursor")
    if not raw or len(raw) > MAX_CURSOR_LENGTH or not re.fullmatch(r"[A-Za-z0-9_-]+", raw):
        raise invalid
    try:
        decoded = base64.b64decode(raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True)
        data: Any = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise invalid from None
    if not isinstance(data, dict) or set(data) != _CURSOR_KEYS:
        raise invalid
    stamp, txid = data["settled_at"], data["txid"]
    if not isinstance(stamp, str) or not isinstance(txid, str) or not _TXID_RE.match(txid):
        raise invalid
    try:
        settled_at = parse_since(stamp)
    except PublicFeedError:
        raise invalid from None
    if settled_at is None:
        raise invalid
    return settled_at, txid


def _item(txid: str, rail: str, settled_at: datetime, gross_sompi: int, asset: str, chain: str) -> dict[str, Any]:
    return {
        "txid": txid,
        "rail": rail,
        "timestamp": _utc_z(settled_at),
        "amount_sompi": int(gross_sompi),
        "settlement_asset": asset,
        "settlement_network": chain,
    }


@router.get(
    "/public/feed",
    summary="Public feed of settled KasGate Pay payments",
    dependencies=[Depends(limit_by_ip(RATE_LIMIT_PUBLIC_FEED))],
    response_model=None,
)
async def public_feed(
    maker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
    since: Annotated[str | None, Query(max_length=64)] = None,
    cursor: Annotated[str | None, Query(max_length=MAX_CURSOR_LENGTH)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
) -> Response:
    try:
        since_at = parse_since(since)
        after = decode_cursor(cursor)
    except PublicFeedError as exc:
        return exc.response()

    forward = since_at is not None  # oldest first when a poller supplies `since`
    stmt = select(
        PayOrder.kas_tx_id,
        PayOrder.rail,
        PayOrder.settled_at,
        PayOrder.gross_sompi,
        PayOrder.settlement_asset,
        PayOrder.settlement_chain,
    ).where(
        PayOrder.status == "settled",
        PayOrder.demo.is_(False),
        PayOrder.kas_tx_id.is_not(None),
        PayOrder.settled_at.is_not(None),
    )
    if since_at is not None:
        stmt = stmt.where(PayOrder.settled_at >= since_at)
    if after is not None:
        cursor_at, cursor_txid = after
        if forward:
            stmt = stmt.where(
                or_(
                    PayOrder.settled_at > cursor_at,
                    and_(PayOrder.settled_at == cursor_at, PayOrder.kas_tx_id > cursor_txid),
                )
            )
        else:
            stmt = stmt.where(
                or_(
                    PayOrder.settled_at < cursor_at,
                    and_(PayOrder.settled_at == cursor_at, PayOrder.kas_tx_id < cursor_txid),
                )
            )
    if forward:
        stmt = stmt.order_by(PayOrder.settled_at.asc(), PayOrder.kas_tx_id.asc())
    else:
        stmt = stmt.order_by(PayOrder.settled_at.desc(), PayOrder.kas_tx_id.desc())
    async with maker() as db:
        rows = (await db.execute(stmt.limit(limit + 1))).all()

    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [
        _item(str(txid), rail, settled_at, gross, asset, chain)
        for txid, rail, settled_at, gross, asset, chain in rows
        if txid is not None and settled_at is not None
    ]
    next_cursor: str | None = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_cursor(last.settled_at, str(last.kas_tx_id))
    return JSONResponse(
        content={
            "network": get_settings().kaspa_network,
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
        },
        headers={"Cache-Control": CACHE_CONTROL},
    )


class PublicFeedCorsMiddleware:
    """Outermost: `GET /v1/public/feed` (and its preflight) is readable by any browser origin.

    The gateway's CORS allow-list stays as configured for every other route; this only adds
    `Access-Control-Allow-Origin: *` (never with credentials) on the public feed path.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("path") != PUBLIC_FEED_PATH:
            await self.app(scope, receive, send)
            return
        if scope.get("method") == "OPTIONS":
            await send(
                {
                    "type": "http.response.start",
                    "status": 204,
                    "headers": [
                        (b"access-control-allow-origin", b"*"),
                        (b"access-control-allow-methods", b"GET, HEAD, OPTIONS"),
                        (b"access-control-allow-headers", b"*"),
                        (b"access-control-max-age", b"600"),
                        (b"content-length", b"0"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_public(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Access-Control-Allow-Origin"] = "*"
                if "access-control-allow-credentials" in headers:
                    del headers["access-control-allow-credentials"]
            await send(message)

        await self.app(scope, receive, send_public)
