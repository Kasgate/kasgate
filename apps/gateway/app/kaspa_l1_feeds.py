"""Pay-per-call Kaspa L1 and KCC-20 inspector feeds under GET /internal/feeds/*.

Every route requires the shared X-KasGate-Feed-Secret header and answers 404 without it:
* /internal/feeds/kaspa-utxos -> public /p/kaspa-utxos (Testnet-10 and Mainnet)
* /internal/feeds/kaspa-tx-decode -> public /p/kaspa-tx-decode (Testnet-10 and Mainnet)
* /internal/feeds/kcc20-decode -> public /p/kcc20-decode (Testnet-10 only; returns 404 on Mainnet)
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Final, cast

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.config import get_settings
from app.deps import PaymentVerifier, get_engine, get_http_client
from app.feeds import require_feed_secret
from app.payments import RpcUnavailableError

logger = logging.getLogger("kasgate.kaspa_l1_feeds")

router = APIRouter(prefix="/internal/feeds", tags=["internal"], include_in_schema=False)

TESTNET_10_NETWORK: Final = "kaspa:testnet-10"
KASPA_L1_FEED_PRICE_SOMPI: Final = 60_000_000
KASPA_L1_FEED_CATEGORY: Final = "kaspa"


def _serialize_inspector_result(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        data = dict(value)
    elif hasattr(value, "model_dump"):
        dumped = value.model_dump(mode="json")
        if not isinstance(dumped, dict):
            raise TypeError(f"expected dict from model_dump, got {type(dumped).__name__}")
        data = dumped
    elif dataclasses.is_dataclass(value) and not isinstance(value, type):
        data = dataclasses.asdict(value)
    else:
        raise TypeError(f"unsupported inspector result type: {type(value).__name__}")
    data.setdefault("fetched_at", datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    return data


@router.get("/kaspa-utxos", dependencies=[Depends(require_feed_secret)])
async def kaspa_utxos_feed(
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    address: Annotated[str, Query(min_length=10, max_length=128)],
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    min_confirmations: Annotated[int, Query(ge=0, le=100_000)] = 0,
) -> dict[str, Any]:
    from app.kaspa_l1_inspector import (
        InvalidKaspaInputError,
        KaspaEngineLike,
        KaspaUpstreamError,
        UnsupportedNetworkError,
        inspect_address_utxos,
    )

    settings = get_settings()
    try:
        summary = await inspect_address_utxos(
            address,
            engine=cast(KaspaEngineLike, engine),
            network=settings.kaspa_network,
            limit=limit,
            min_confirmations=min_confirmations,
        )
    except InvalidKaspaInputError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except UnsupportedNetworkError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (RpcUnavailableError, KaspaUpstreamError) as exc:
        detail = exc.message if isinstance(exc, RpcUnavailableError) else str(exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc
    return _serialize_inspector_result(summary)


@router.get("/kaspa-tx-decode", dependencies=[Depends(require_feed_secret)])
async def kaspa_tx_decode_feed(
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    engine: Annotated[PaymentVerifier, Depends(get_engine)],
    tx_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> dict[str, Any]:
    from app.kaspa_l1_inspector import (
        InvalidKaspaInputError,
        KaspaEngineLike,
        KaspaTxNotFoundError,
        KaspaUpstreamError,
        UnsupportedNetworkError,
        decode_kaspa_tx,
    )

    settings = get_settings()
    try:
        decoded = await decode_kaspa_tx(
            tx_id,
            network=settings.kaspa_network,
            http_client=client,
            engine=cast(KaspaEngineLike, engine),
        )
    except InvalidKaspaInputError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except (UnsupportedNetworkError, KaspaTxNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (RpcUnavailableError, KaspaUpstreamError) as exc:
        detail = exc.message if isinstance(exc, RpcUnavailableError) else str(exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.") from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Upstream Kaspa indexer returned HTTP {exc.response.status_code}.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("upstream Kaspa explorer request failed: %s: %s", type(exc).__name__, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Upstream Kaspa explorer request failed.",
        ) from exc
    return _serialize_inspector_result(decoded)


@router.get("/kcc20-decode", dependencies=[Depends(require_feed_secret)])
async def kcc20_decode_feed(
    client: Annotated[httpx.AsyncClient, Depends(get_http_client)],
    tx_id: Annotated[str, Query(min_length=1, max_length=128)],
) -> dict[str, Any]:
    from app.kaspa_l1_inspector import (
        InvalidKaspaInputError,
        KaspaTxNotFoundError,
        KaspaUpstreamError,
        UnsupportedNetworkError,
        decode_kcc20_tx,
    )

    settings = get_settings()
    if settings.kaspa_network != TESTNET_10_NETWORK:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="kcc20-decode is only available on kaspa:testnet-10.",
        )
    try:
        decoded = await decode_kcc20_tx(
            tx_id,
            network=settings.kaspa_network,
            http_client=client,
        )
    except (UnsupportedNetworkError, KaspaTxNotFoundError) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidKaspaInputError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except (RpcUnavailableError, KaspaUpstreamError) as exc:
        detail = exc.message if isinstance(exc, RpcUnavailableError) else str(exc)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.") from exc
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Upstream Kaspa indexer returned HTTP {exc.response.status_code}.",
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("upstream Kaspa explorer request failed: %s: %s", type(exc).__name__, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Upstream Kaspa explorer request failed.",
        ) from exc
    return _serialize_inspector_result(decoded)
