"""Application entrypoint: lifespan wiring, CORS, health check, and routers."""

import asyncio
import contextlib
import functools
import logging
from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent_budgets import agent_self_router
from app.agent_budgets import router as agent_budgets_router
from app.api_routes import router as api_router
from app.api_routes import well_known_router
from app.buyer_receipts import router as buyer_receipts_router
from app.chain_guard import verify_chain_markers
from app.channel_gateway import SqlChannelStore, webhook_hook
from app.channel_gateway import merchant_router as channels_merchant_router
from app.channel_gateway import router as channels_router
from app.channels import PublicApiLookup, assert_channels_allowed, run_channel_watcher
from app.config import get_settings
from app.covenants_router import router as covenants_router
from app.db import engine as db_engine
from app.debit_sweeper import DebitSweeper
from app.deps import get_sessionmaker
from app.directory_playground import router as directory_playground_router
from app.disputes import router as disputes_router
from app.error_alerts import install_error_alerts
from app.failed_delivery import router as failed_delivery_router
from app.failed_delivery import sweep_pass as failed_delivery_sweep_pass
from app.faucet import router as faucet_router
from app.feeds import router as feeds_router
from app.fees import HEADER_FEE_VERSION, FeeVersionMiddleware
from app.fees_routes import router as fees_router
from app.invoice_swaps_routes import router as invoice_swaps_router
from app.kaspa_address_tx_feeds import router as kaspa_address_tx_feeds_router
from app.kaspa_engine import engine as kaspa_engine
from app.kaspa_l1_feeds import router as kaspa_l1_feeds_router
from app.kaspa_worker_health import WorkerHealthPublisher, collect_worker_states
from app.l1_webhooks import L1WebhookWatcher
from app.l1_webhooks import router as l1_webhooks_router
from app.ledger import LedgerWorker
from app.load_protection import DirectoryCacheMiddleware, LoadProtectionMiddleware
from app.merchant_email_verify import router as merchant_email_verify_router
from app.merchant_showcase import router as merchant_showcase_router
from app.mpp import HEADER_PAYMENT_RECEIPT, HEADER_WWW_AUTHENTICATE
from app.node_health import NodeHealthJob
from app.onboarding import router as onboarding_router
from app.openapi_discovery import install_discovery_routes
from app.openapi_spec import router as openapi_spec_router
from app.oracle import KasUsdOracle
from app.pay_addresses import lookup_payer_address
from app.pay_checkout import router as pay_checkout_router
from app.pay_links import router as pay_links_router
from app.pay_ops import router as pay_ops_router
from app.pay_phase_c import router as pay_phase_c_router
from app.pay_routes import router as pay_stablecoin_router
from app.pos_routes import PosTokenIsolationMiddleware
from app.pos_routes import router as pos_router
from app.prepaid import router as prepaid_router
from app.pricing_abuse import NoOpSlashingHook
from app.private402 import PrivateConfigError
from app.proxy import NoStorePaidMiddleware
from app.proxy import router as proxy_router
from app.public_cors import PublicDiscoveryCorsMiddleware
from app.public_feed import PublicFeedCorsMiddleware
from app.public_feed import router as public_feed_router
from app.receipts import router as receipts_router
from app.refunds import router as refunds_router
from app.reputation import ReputationJob
from app.schema_guard import check_database_schema
from app.schemas import (
    HEADER_FAILED_DELIVERY_CREDIT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_PREPAID_RECEIPT,
    HEADER_RECEIPT,
    HEADER_RESPONSE_HASH,
    HEADER_TRIAL_LIMIT,
    HEADER_TRIAL_OFFER,
    HEADER_TRIAL_RECEIPT,
    HEADER_TRIAL_REMAINING,
    HealthStatus,
)
from app.security import PrivateRequestPrivacyMiddleware, RateLimited, build_upstream_client, build_webhook_client
from app.security_headers import SecurityHeadersMiddleware
from app.swap.runtime import SwapRuntime, start_swap_runtime
from app.trials import router as trials_router
from app.utility_feeds import router as utility_feeds_router
from app.utility_pack import router as utility_pack_router
from app.walletless_auth import router as walletless_auth_router
from app.webhooks import WebhookDispatcher
from app.webhooks import router as webhooks_router

logger = logging.getLogger("kasgate.main")

APP_VERSION = "1.0.0"

__all__ = ["app", "create_app", "kaspa_engine"]

STABLECOIN_ROUTE_PREFIX = "/v1/pay/stablecoin/"
STABLECOIN_ROUTE_MARKER = "/pay/stablecoin/"


def iter_leaf_routes(routes: Iterable[object]) -> Iterator[object]:
    """Every endpoint route, descending into included routers: recent FastAPI keeps an included router as one
    lazy route (its ``original_router``) instead of copying its routes onto the app."""
    for route in routes:
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from iter_leaf_routes(nested.routes)
        else:
            yield route


def stablecoin_route_count(app: FastAPI) -> int:
    """How many routes serve /v1/pay/stablecoin/* (one per operation when mounted exactly once). A lazily included
    route still carries its router-relative path (/pay/stablecoin/...), a copied one the full /v1/... path."""
    return sum(1 for route in iter_leaf_routes(app.routes) if STABLECOIN_ROUTE_MARKER in getattr(route, "path", ""))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    await check_database_schema(db_engine)
    redis: Redis = Redis.from_url(settings.redis_url, decode_responses=True)
    try:
        await verify_chain_markers(get_sessionmaker(), redis, settings)
    except BaseException:
        await redis.aclose()  # never leak the client when the chain guard refuses to start
        raise
    http_client = build_upstream_client()
    app.state.redis = redis
    app.state.http_client = http_client
    app.state.oracle = KasUsdOracle(settings, redis, http_client=http_client)
    app.state.engine = kaspa_engine
    webhook_client = build_webhook_client(settings.webhook_timeout_seconds)
    app.state.webhook_client = webhook_client
    dispatcher = WebhookDispatcher(get_sessionmaker(), webhook_client)
    app.state.webhook_dispatcher = dispatcher
    if settings.webhook_dispatcher_enabled:
        dispatcher.start()
    l1_webhook_watcher = L1WebhookWatcher(get_sessionmaker(), kaspa_engine, webhook_client)
    app.state.l1_webhook_watcher = l1_webhook_watcher
    if settings.l1_webhook_watcher_enabled:
        l1_webhook_watcher.start()
    ledger_worker = LedgerWorker(get_sessionmaker(), kaspa_engine, extra_passes=[failed_delivery_sweep_pass])
    app.state.ledger_worker = ledger_worker
    if settings.ledger_worker_enabled:
        ledger_worker.start()
    debit_sweeper = DebitSweeper(get_sessionmaker(), redis)
    app.state.debit_sweeper = debit_sweeper
    if settings.prepaid_debit_sweeper_enabled:
        debit_sweeper.start()
    reputation_job = ReputationJob(get_sessionmaker())
    app.state.reputation_job = reputation_job
    if settings.reputation_job_enabled:
        reputation_job.start()
    node_health_job = NodeHealthJob(get_sessionmaker(), redis, http_client)
    app.state.node_health_job = node_health_job
    if settings.node_health_job_enabled:
        node_health_job.start()
    # kasgate-channels-v1 (testnet-10): read-only public API client for open checks and the spend watcher.
    assert_channels_allowed(settings)
    lookup_client = httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    channel_lookup = PublicApiLookup(lookup_client)
    app.state.channel_lookup = channel_lookup
    # KasGate Pay merchant ops: best-effort payer address of a verified payment (the network's public REST API,
    # read-only).
    app.state.pay_payer_lookup = functools.partial(
        lookup_payer_address, http_client=lookup_client, network=settings.kaspa_network
    )
    channel_watcher: asyncio.Task[None] | None = None
    await kaspa_engine.start()
    rpc_worker_health = WorkerHealthPublisher(redis, kaspa_engine, settings.kaspa_network)
    rpc_worker_health.start()
    app.state.rpc_worker_health = rpc_worker_health
    # Wave 4C: stablecoin swap router, buyer 2-output verifier, destination-chain payout verifier and the background
    # swap poller (app.swap.runtime); stopped before the HTTP clients, Redis and the database close.
    swap_runtime: SwapRuntime | None = None
    try:
        # Inside the startup try: a bad SWAP_POLLER_* / SWAP_DEST_* value refuses to start, and the finally below
        # still stops the workers started above and closes the clients, the engine and the database.
        swap_runtime = start_swap_runtime(
            app.state,
            settings,
            get_sessionmaker(),
            http_client=http_client,
            rate=app.state.oracle.get_rate,
            engine=kaspa_engine,
        )
        if settings.channels_enabled:
            channel_watcher = asyncio.create_task(
                run_channel_watcher(
                    kaspa_engine, channel_lookup, SqlChannelStore(get_sessionmaker()), webhook_hook(get_sessionmaker())
                )
            )
        yield
    finally:
        if swap_runtime is not None:
            await swap_runtime.stop()
        if channel_watcher is not None:
            channel_watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await channel_watcher
        await lookup_client.aclose()
        await dispatcher.stop()
        await l1_webhook_watcher.stop()
        await ledger_worker.stop()
        await debit_sweeper.stop()
        await reputation_job.stop()
        await node_health_job.stop()
        await rpc_worker_health.stop()
        await kaspa_engine.stop()
        await webhook_client.aclose()
        await http_client.aclose()
        await redis.aclose()
        await db_engine.dispose()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="KasGate",
        version=APP_VERSION,
        description="HTTP 402 payment gateway: pay per request in KAS, settle on the Kaspa network.",
        lifespan=lifespan,
    )
    # Inside CORS: resolves X-KasGate-Fee-Version (dual-rate 402, app.fees) for every request.
    # Innermost for load protection: rejections still pass through CORS and cache control.
    app.add_middleware(LoadProtectionMiddleware)
    app.add_middleware(PosTokenIsolationMiddleware)
    app.add_middleware(FeeVersionMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            HEADER_PAYMENT_REQUIRED,
            HEADER_PAYMENT_SIGNATURE,
            HEADER_PAYMENT_RESPONSE,
            HEADER_PREPAID_RECEIPT,
            HEADER_TRIAL_OFFER,
            HEADER_TRIAL_RECEIPT,
            HEADER_TRIAL_LIMIT,
            HEADER_TRIAL_REMAINING,
            HEADER_FAILED_DELIVERY_CREDIT,
            HEADER_RESPONSE_HASH,
            HEADER_RECEIPT,
            HEADER_FEE_VERSION,
            HEADER_WWW_AUTHENTICATE,
            HEADER_PAYMENT_RECEIPT,
        ],
        max_age=600,
    )
    app.add_middleware(NoStorePaidMiddleware)
    # Baseline security headers (nosniff, frame DENY, referrer policy, HSTS over HTTPS / on mainnet) on every response.
    app.add_middleware(SecurityHeadersMiddleware, kaspa_network=settings.kaspa_network)
    install_error_alerts(app)
    # Outermost: an encrypted request's caller IP is hashed and cleared before any other code or log sees it.
    app.add_middleware(PrivateRequestPrivacyMiddleware)
    # Outermost of all: public CORS (Access-Control-Allow-Origin: *) on GET /v1/public/feed only.
    app.add_middleware(PublicFeedCorsMiddleware)
    # Outermost of all: public CORS (Access-Control-Allow-Origin: *) on public discovery and 402 routes only.
    app.add_middleware(PublicDiscoveryCorsMiddleware)
    app.add_middleware(DirectoryCacheMiddleware)
    app.include_router(api_router)
    app.include_router(walletless_auth_router)
    app.include_router(public_feed_router, prefix="/v1")
    app.include_router(well_known_router)
    app.include_router(refunds_router)
    app.include_router(failed_delivery_router)
    app.include_router(prepaid_router)
    app.include_router(trials_router)
    app.include_router(faucet_router)
    app.include_router(feeds_router)
    app.include_router(utility_feeds_router)
    app.include_router(utility_pack_router)
    app.include_router(merchant_showcase_router)
    app.include_router(merchant_email_verify_router)
    app.include_router(onboarding_router)
    app.include_router(fees_router)
    app.include_router(webhooks_router)
    app.include_router(l1_webhooks_router)
    app.include_router(agent_budgets_router)
    app.include_router(agent_self_router)
    app.include_router(directory_playground_router)
    app.include_router(kaspa_l1_feeds_router)
    app.include_router(kaspa_address_tx_feeds_router)
    app.include_router(proxy_router)
    app.include_router(receipts_router)
    app.include_router(channels_router)
    app.include_router(channels_merchant_router)
    app.include_router(pay_checkout_router)
    app.include_router(pay_ops_router)
    app.include_router(buyer_receipts_router)
    app.include_router(pay_links_router)
    app.include_router(pay_phase_c_router)
    app.include_router(pos_router)
    app.include_router(openapi_spec_router)
    app.include_router(covenants_router)
    app.include_router(disputes_router)
    app.include_router(invoice_swaps_router)
    app.state.slashing_hook = NoOpSlashingHook()
    # /v1/pay/stablecoin/* (app.pay_routes) is mounted by app.receipts on its /v1 router. Mount it here only if that
    # ever stops being the case, so the stablecoin routes always exist exactly once (never duplicated).
    if stablecoin_route_count(app) == 0:
        app.include_router(pay_stablecoin_router, prefix="/v1")

    @app.exception_handler(RateLimited)
    async def rate_limited_handler(_request: Request, exc: RateLimited) -> JSONResponse:
        return exc.response()

    @app.exception_handler(PrivateConfigError)
    async def private_config_handler(_request: Request, exc: PrivateConfigError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message, "error": exc.error})

    @app.get("/healthz", response_model=HealthStatus, tags=["system"])
    async def healthz(
        request: Request,
        maker: async_sessionmaker[AsyncSession] = Depends(get_sessionmaker),
    ) -> HealthStatus:
        database_ok = False
        redis_ok = False
        try:
            async with maker() as session:
                await session.execute(text("SELECT 1"))
            database_ok = True
        except Exception:
            logger.warning("health check: database unreachable", exc_info=True)
        try:
            redis_ok = bool(await app.state.redis.ping())
        except Exception:
            logger.warning("health check: redis unreachable", exc_info=True)
        rpc_ok = kaspa_engine.is_connected()
        # Node handshake (get_server_info): last known state, kept after a refusal so the diagnostic stays visible
        # (None = no handshake has run yet). A connected node must be on the right network, synced and UTXO-indexed.
        node_network_ok = kaspa_engine.node_network_ok
        node_synced = kaspa_engine.node_synced
        node_utxo_index = kaspa_engine.node_utxo_index
        virtual_daa_score = kaspa_engine.node_virtual_daa_score
        node_ok = node_network_ok is True and node_synced is True and node_utxo_index is True
        # Pinned failover telemetry: running on a fallback is still "ok" (the health monitor alerts on the failover).
        rpc = kaspa_engine.rpc_status()
        publisher = getattr(request.app.state, "rpc_worker_health", None)
        workers = await collect_worker_states(
            getattr(request.app.state, "redis", None) if redis_ok else None,
            kaspa_engine,
            settings.kaspa_network,
            publisher.worker_id if publisher is not None else "local",
        )
        return HealthStatus(
            status="ok" if database_ok and redis_ok and rpc_ok and node_ok else "degraded",
            network=settings.kaspa_network,
            database=database_ok,
            redis=redis_ok,
            kaspa_rpc=rpc_ok,
            node_network_ok=node_network_ok,
            node_synced=node_synced,
            node_utxo_index=node_utxo_index,
            virtual_daa_score=virtual_daa_score,
            rpc_configured_nodes=rpc["rpc_configured_nodes"],
            rpc_active_url=rpc["rpc_active_url"],
            rpc_using_fallback=rpc["rpc_using_fallback"],
            rpc_failover_count=rpc["rpc_failover_count"],
            rpc_last_failover_at=rpc["rpc_last_failover_at"],
            rpc_quorum_nodes=rpc["rpc_quorum_nodes"],
            rpc_workers=workers["rpc_workers"],
            rpc_workers_complete=workers["rpc_workers_complete"],
            rpc_failover_count_total=workers["rpc_failover_count_total"],
            rpc_same_node_reconnect_count=workers["rpc_same_node_reconnect_count"],
            rpc_same_node_reconnect_count_total=workers["rpc_same_node_reconnect_count_total"],
        )

    @app.get("/robots.txt", include_in_schema=False)
    async def robots_txt() -> PlainTextResponse:
        return PlainTextResponse("User-agent: *\nAllow: /\n", media_type="text/plain; charset=utf-8")

    install_discovery_routes(app)
    return app


app = create_app()
