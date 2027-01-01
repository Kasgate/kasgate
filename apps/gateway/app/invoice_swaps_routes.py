"""FastAPI routes for external invoice swaps (/v1/invoice-swaps)."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Final
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.deps import RateProvider, get_db_session, get_http_client, get_oracle, get_redis
from app.invoice_swaps_schemas import (
    InvoiceSwapConfigResponse,
    InvoiceSwapErrorBody,
    InvoiceSwapPaymentCreateRequest,
    InvoiceSwapPaymentResponse,
    InvoiceSwapQuoteRequest,
    InvoiceSwapQuoteResponse,
    InvoiceSwapSubmitTxRequest,
)
from app.invoice_swaps_service import (
    InvoiceSwapError,
    build_config_response,
    cancel_payment,
    create_payment,
    create_quote,
    get_payment,
    submit_payment_tx,
    sync_payment,
)
from app.security import rate_limit_subject
from app.swap.destination import RailDestinationVerifier
from app.swap.oracle import GatewayRateOracleFeed, MultiSourceOracleFeed
from app.swap.types import OracleQuote, SwapError
from app.swap.verifier import NodeBuyerTxVerifier


class InvoiceSwapRoute(APIRoute):
    """Reject new invoice swaps when the feature is off, before reading or validating the body."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()
        creates = "POST" in (self.methods or set()) and self.path in (
            "/v1/invoice-swaps/quotes",
            "/v1/invoice-swaps/payments",
        )

        async def handler(request: Request) -> Response:
            if creates:
                settings = get_settings()
                if not settings.invoice_swaps_active or settings.invoice_swaps_kill_switch:
                    return _error_response(
                        InvoiceSwapError("payment_unavailable", "Invoice swaps are currently unavailable.", 503)
                    )
            return await original(request)

        return handler


router = APIRouter(prefix="/v1/invoice-swaps", tags=["invoice-swaps"], route_class=InvoiceSwapRoute)

DbSession = Annotated[AsyncSession, Depends(get_db_session)]

_MOCK_X402_PAY_TO_PREFIX: Final = "0x40200000000000000000000000000000"
_BASE_USDC_CONTRACT: Final = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


def _error_response(exc: InvoiceSwapError) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
    body = InvoiceSwapErrorBody(error=exc.code, message=exc.message, detail=exc.detail).model_dump(
        mode="json", exclude_none=True
    )
    return JSONResponse(status_code=exc.status_code, content=body, headers=headers)


async def _oracle_snapshot(
    request: Request,
    settings: Settings,
    http_client: httpx.AsyncClient,
    oracle: RateProvider,
) -> OracleQuote:
    swap_router = getattr(request.app.state, "swap_router", None)
    if swap_router is not None and getattr(swap_router, "oracle", None) is not None:
        try:
            quote: OracleQuote = await swap_router.oracle.snapshot()
            return quote
        except SwapError as exc:
            raise InvoiceSwapError("price_guard", "Live exchange pricing is temporarily unavailable.", 503) from exc
    if settings.swap_provider_mode == "mock":
        feed = GatewayRateOracleFeed(oracle.get_rate)
        try:
            return await feed.snapshot()
        except Exception as exc:
            raise InvoiceSwapError("price_guard", "Live exchange pricing is temporarily unavailable.", 503) from exc
    live_feed = MultiSourceOracleFeed(settings, http_client)
    try:
        return await live_feed.snapshot()
    except Exception as exc:
        raise InvoiceSwapError("price_guard", "Live exchange pricing is temporarily unavailable.", 503) from exc


def _client_country(request: Request) -> str | None:
    return request.headers.get("cf-ipcountry") or request.headers.get("x-country-code")


@router.get("/config", response_model=InvoiceSwapConfigResponse)
async def invoice_swap_config() -> InvoiceSwapConfigResponse:
    """Return active rails, limits, and simulation mode for external invoice swaps."""
    return build_config_response(get_settings())


@router.post(
    "/quotes",
    response_model=InvoiceSwapQuoteResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        403: {"model": InvoiceSwapErrorBody},
        409: {"model": InvoiceSwapErrorBody},
        422: {"model": InvoiceSwapErrorBody},
        429: {"model": InvoiceSwapErrorBody},
        503: {"model": InvoiceSwapErrorBody},
    },
)
async def invoice_swap_create_quote(
    payload: InvoiceSwapQuoteRequest,
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    oracle: Annotated[RateProvider, Depends(get_oracle)],
) -> Response:
    """Request a fixed-output quote to pay an external invoice with KAS. Creates no partner order."""
    settings = get_settings()
    try:
        oracle_quote = await _oracle_snapshot(request, settings, http_client, oracle)
        result = await create_quote(
            session,
            redis,
            settings,
            http_client,
            payload=payload,
            oracle_quote=oracle_quote,
            client_ip=rate_limit_subject(request),
            country_code=_client_country(request),
        )
    except InvoiceSwapError as exc:
        return _error_response(exc)
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=result.model_dump(mode="json"))


@router.post(
    "/payments",
    response_model=InvoiceSwapPaymentResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        400: {"model": InvoiceSwapErrorBody},
        403: {"model": InvoiceSwapErrorBody},
        404: {"model": InvoiceSwapErrorBody},
        409: {"model": InvoiceSwapErrorBody},
        422: {"model": InvoiceSwapErrorBody},
        429: {"model": InvoiceSwapErrorBody},
        503: {"model": InvoiceSwapErrorBody},
    },
)
async def invoice_swap_create_payment(
    payload: InvoiceSwapPaymentCreateRequest,
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    payment_secret: Annotated[str | None, Header(alias="X-Payment-Secret")] = None,
) -> Response:
    """Create a payment order from an accepted quote and return deposit instructions."""
    settings = get_settings()
    try:
        result = await create_payment(
            session,
            redis,
            settings,
            http_client,
            payload=payload,
            idempotency_key=idempotency_key,
            payment_secret=payment_secret,
            client_ip=rate_limit_subject(request),
            country_code=_client_country(request),
        )
    except InvoiceSwapError as exc:
        return _error_response(exc)
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=result.model_dump(mode="json"))


@router.get(
    "/payments/{payment_id}",
    response_model=InvoiceSwapPaymentResponse,
    responses={404: {"model": InvoiceSwapErrorBody}, 429: {"model": InvoiceSwapErrorBody}},
)
async def invoice_swap_get_payment(
    payment_id: UUID,
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    payment_secret: Annotated[str | None, Header(alias="X-Payment-Secret")] = None,
) -> Response:
    """Fetch current status and hashes for an external invoice payment."""
    try:
        result = await get_payment(
            session,
            redis,
            payment_id=payment_id,
            payment_secret=payment_secret,
            client_ip=rate_limit_subject(request),
        )
    except InvoiceSwapError as exc:
        return _error_response(exc)
    return JSONResponse(status_code=status.HTTP_200_OK, content=result.model_dump(mode="json"))


@router.post(
    "/payments/{payment_id}/payment",
    response_model=InvoiceSwapPaymentResponse,
    responses={
        404: {"model": InvoiceSwapErrorBody},
        409: {"model": InvoiceSwapErrorBody},
        422: {"model": InvoiceSwapErrorBody},
    },
)
async def invoice_swap_submit_tx(
    payment_id: UUID,
    payload: InvoiceSwapSubmitTxRequest,
    request: Request,
    session: DbSession,
    payment_secret: Annotated[str | None, Header(alias="X-Payment-Secret")] = None,
) -> Response:
    """Bind the buyer's Kaspa deposit transaction id to an awaiting payment."""
    settings = get_settings()
    buyer_verifier = getattr(request.app.state, "swap_buyer_verifier", None)
    verifier = buyer_verifier if isinstance(buyer_verifier, NodeBuyerTxVerifier) else None
    try:
        result = await submit_payment_tx(
            session,
            settings,
            payment_id=payment_id,
            payment_secret=payment_secret,
            txid=payload.txid,
            buyer_verifier=verifier,
        )
    except InvoiceSwapError as exc:
        return _error_response(exc)
    return JSONResponse(status_code=status.HTTP_200_OK, content=result.model_dump(mode="json"))


@router.post(
    "/payments/{payment_id}/sync",
    response_model=InvoiceSwapPaymentResponse,
    responses={
        404: {"model": InvoiceSwapErrorBody},
        429: {"model": InvoiceSwapErrorBody},
        503: {"model": InvoiceSwapErrorBody},
    },
)
async def invoice_swap_sync_payment(
    payment_id: UUID,
    request: Request,
    session: DbSession,
    redis: Annotated[Redis, Depends(get_redis)],
    http_client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    payment_secret: Annotated[str | None, Header(alias="X-Payment-Secret")] = None,
) -> Response:
    """Refresh swap partner status and verify destination payout or KAS refund."""
    settings = get_settings()
    dest = getattr(request.app.state, "destination_verifier", None)
    verifier = dest if isinstance(dest, RailDestinationVerifier) else None
    try:
        result = await sync_payment(
            session,
            redis,
            settings,
            http_client,
            payment_id=payment_id,
            payment_secret=payment_secret,
            destination_verifier=verifier,
        )
    except InvoiceSwapError as exc:
        return _error_response(exc)
    return JSONResponse(status_code=status.HTTP_200_OK, content=result.model_dump(mode="json"))


@router.post(
    "/payments/{payment_id}/cancel",
    response_model=InvoiceSwapPaymentResponse,
    responses={404: {"model": InvoiceSwapErrorBody}, 409: {"model": InvoiceSwapErrorBody}},
)
async def invoice_swap_cancel_payment(
    payment_id: UUID,
    session: DbSession,
    payment_secret: Annotated[str | None, Header(alias="X-Payment-Secret")] = None,
) -> Response:
    """Cancel an unpaid order awaiting payment."""
    try:
        result = await cancel_payment(session, payment_id=payment_id, payment_secret=payment_secret)
    except InvoiceSwapError as exc:
        return _error_response(exc)
    return JSONResponse(status_code=status.HTTP_200_OK, content=result.model_dump(mode="json"))


@router.api_route("/test-x402", methods=["GET", "POST"], include_in_schema=False)
async def invoice_swap_mock_x402(
    request: Request,
    payment_signature: Annotated[str | None, Header(alias="PAYMENT-SIGNATURE")] = None,
) -> Response:
    """Testnet-only mock x402 transaction-proof endpoint for Base USDC invoice swap testing."""
    settings = get_settings()
    if settings.kaspa_network != "kaspa:testnet-10" or settings.swap_provider_mode != "mock":
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error": "not_found", "message": "Endpoint not found."},
        )
    if payment_signature:
        try:
            decoded: Any = json.loads(base64.b64decode(payment_signature.strip(), validate=True))
            tx_hash = str((decoded.get("payload") or {}).get("txHash") or "").strip()
        except Exception:
            tx_hash = ""
        if len(tx_hash) == 64:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "simulated": True,
                    "delivered": True,
                    "txHash": tx_hash,
                    "message": "Simulated Base USDC transaction proof accepted.",
                },
            )
    now = datetime.now(UTC)
    expires_at = (now + timedelta(seconds=600)).isoformat().replace("+00:00", "Z")
    single_use_pay_to = f"{_MOCK_X402_PAY_TO_PREFIX}{int(now.timestamp()) % 10**8:08d}"
    challenge = {
        "x402Version": 2,
        "accepts": [
            {
                "scheme": "exact",
                "network": "eip155:8453",
                "asset": _BASE_USDC_CONTRACT,
                "amount": "1000000",
                "payTo": single_use_pay_to,
                "maxTimeoutSeconds": 600,
                "extra": {
                    "assetTransferMethod": "transaction-proof",
                    "binding": "instrument",
                    "expiresAt": expires_at,
                },
            }
        ],
        "simulated": True,
    }
    encoded = base64.b64encode(json.dumps(challenge, separators=(",", ":")).encode("utf-8")).decode("ascii")
    return JSONResponse(
        status_code=status.HTTP_402_PAYMENT_REQUIRED,
        content=challenge,
        headers={"PAYMENT-REQUIRED": encoded},
    )
