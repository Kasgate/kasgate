"""Process wiring of the stablecoin swap stack (Wave 4C), started and stopped by ``app.main``'s lifespan.

``start_swap_runtime`` puts the three collaborators the ``/v1/pay/stablecoin/*`` routes, the hosted checkout and the
poller share on ``app.state``:

* ``swap_router``: ``StablecoinSettlementRouter`` (testnet-10 mock mode: ``MockSwapProvider``; live mode: ChangeNOW ->
  Changelly, each only when its API keys are configured). Only built while stablecoin settlement is active.
* ``swap_buyer_verifier``: ``NodeBuyerTxVerifier`` over the Kaspa engine's UTXO index (the buyer's 2-output tx).
* ``destination_verifier``: the rail-dispatching destination-chain payout verifier (mock on testnet-10 mock mode,
  Base USDC / TRC20 USDT otherwise; an unconfigured rail fails closed).

and starts the background ``SwapPoller`` when it is enabled. ``SwapRuntime.stop`` cancels the poller and closes the
HTTP client the destination verifier owns.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.swap.destination import RailDestinationVerifier, build_destination_verifier
from app.swap.poller import SwapPoller, SwapPollerConfig, poller_config
from app.swap.router import StablecoinSettlementRouter, build_router
from app.swap.verifier import NodeBuyerTxVerifier, UtxoSource

logger = logging.getLogger("kasgate.swap.runtime")


@dataclass
class SwapRuntime:
    router: StablecoinSettlementRouter | None
    buyer_verifier: NodeBuyerTxVerifier
    destination_verifier: RailDestinationVerifier
    poller: SwapPoller
    poller_config: SwapPollerConfig

    async def stop(self) -> None:
        """Cancel and await the poller, then close the destination verifier's own HTTP client (idempotent)."""
        try:
            await self.poller.stop()
        finally:
            await self.destination_verifier.aclose()


def start_swap_runtime(
    state: Any,
    settings: Settings,
    maker: async_sessionmaker[AsyncSession],
    *,
    http_client: httpx.AsyncClient,
    rate: Callable[[], Awaitable[Decimal]],
    engine: UtxoSource,
    environ: Mapping[str, str] | None = None,
) -> SwapRuntime:
    """Build the swap collaborators onto ``state`` and start the poller (when enabled). Call from a running loop."""
    config = poller_config(settings, environ)
    router: StablecoinSettlementRouter | None = None
    if settings.swap_active:
        router = build_router(settings, http_client=http_client, rate=rate)
        state.swap_router = router
    buyer_verifier = NodeBuyerTxVerifier(engine)
    state.swap_buyer_verifier = buyer_verifier
    destination = build_destination_verifier(settings, environ=environ)
    state.destination_verifier = destination
    poller = SwapPoller(state, maker, interval_seconds=config.interval_seconds, batch_size=config.batch_size)
    state.swap_poller = poller
    if config.enabled:
        poller.start()
        logger.info(
            "stablecoin swap poller started (%s mode, every %.1fs)",
            settings.swap_provider_mode,
            config.interval_seconds,
        )
    return SwapRuntime(
        router=router,
        buyer_verifier=buyer_verifier,
        destination_verifier=destination,
        poller=poller,
        poller_config=config,
    )


def primary_live_swap_credentials(settings: Settings) -> tuple[str, str] | None:
    """Return (base_url, api_key) for the primary live swap provider when configured, else None."""
    if settings.changenow_api_key is None:
        return None
    return (settings.changenow_base_url.rstrip("/"), settings.changenow_api_key.get_secret_value())
