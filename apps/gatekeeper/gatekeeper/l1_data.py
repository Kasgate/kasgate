"""Async Kaspa testnet-10 L1 REST data client with strict Pydantic v2 models."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gatekeeper.config import (
    DEFAULT_KASPA_REST_URL,
    TN10_NETWORK,
    ConfigError,
    GateKeeperSettings,
    validate_tn10_address,
    validate_tx_id,
)

# Typical 1-input, 2-output P2PK transaction mass in Kaspa.
STANDARD_TX_MASS = 2_036
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_ALLOWED_TN10_NETWORK_NAMES = frozenset({"kaspa-testnet-10", "testnet-10", "kaspa:testnet-10"})

NonNegativeInt = Annotated[int, Field(ge=0)]
NonNegativeFloat = Annotated[float, Field(ge=0.0, allow_inf_nan=False)]


class L1DataError(RuntimeError):
    """Raised when the Kaspa L1 REST API fails or returns invalid data."""


class L1NotFoundError(L1DataError):
    """Raised when a requested L1 resource (such as a transaction) is not found (HTTP 404)."""


class NetworkStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    network: str
    virtual_daa_score: NonNegativeInt
    blue_score: NonNegativeInt
    block_count: NonNegativeInt
    header_count: NonNegativeInt
    difficulty: NonNegativeFloat
    mempool_size: NonNegativeInt
    is_synced: bool
    sampled_at: datetime


class FeeEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    priority_feerate_sompi_per_mass: NonNegativeFloat
    normal_feerate_sompi_per_mass: NonNegativeFloat
    low_feerate_sompi_per_mass: NonNegativeFloat
    estimated_tx_fee_sompi: Annotated[int, Field(ge=1)]
    sampled_at: datetime


class AddressSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    address: str
    balance_sompi: NonNegativeInt
    utxo_count: NonNegativeInt
    sampled_at: datetime


class TxSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tx_id: str
    accepted: bool
    block_time: NonNegativeInt | None
    inputs_count: NonNegativeInt
    outputs_count: NonNegativeInt
    total_output_sompi: NonNegativeInt
    sampled_at: datetime


class _BlockDagReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    networkName: str
    virtualDaaScore: NonNegativeInt
    blockCount: NonNegativeInt
    headerCount: NonNegativeInt
    difficulty: NonNegativeFloat


class _BlueScoreReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    blueScore: NonNegativeInt


class _KaspadReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mempoolSize: NonNegativeInt
    isSynced: bool


class _FeeBucket(BaseModel):
    model_config = ConfigDict(extra="ignore")

    feerate: NonNegativeFloat


class _FeeEstimateReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    priorityBucket: _FeeBucket
    normalBuckets: list[_FeeBucket] = Field(min_length=1)
    lowBuckets: list[_FeeBucket] = Field(min_length=1)


class _BalanceReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    balance: NonNegativeInt


class _TxOutputReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    amount: NonNegativeInt


class _TxReply(BaseModel):
    model_config = ConfigDict(extra="ignore")

    is_accepted: bool = False
    block_time: NonNegativeInt | None = None
    inputs: list[Any] = Field(default_factory=list)
    outputs: list[_TxOutputReply] = Field(default_factory=list)


class L1DataClient:
    """Async Kaspa testnet-10 REST client with bounded retries and strict response parsing."""

    def __init__(
        self,
        base_url: str = DEFAULT_KASPA_REST_URL,
        *,
        timeout_seconds: float = 10.0,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ConfigError("timeout_seconds must be positive")
        if max_retries < 0 or max_retries > 5:
            raise ConfigError("max_retries must be between 0 and 5")
        if retry_backoff_seconds < 0:
            raise ConfigError("retry_backoff_seconds cannot be negative")

        cleaned_url = base_url.strip().rstrip("/")
        if not cleaned_url.startswith(("http://", "https://")):
            raise ConfigError("base_url must be an http:// or https:// URL")
        if "api.kaspa.org" in cleaned_url.lower():
            raise ConfigError("mainnet Kaspa REST endpoint is forbidden; use testnet-10")

        self._base_url = cleaned_url
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff_seconds
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._timeout = httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 5.0))
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=self._timeout,
            transport=transport,
            headers={"Accept": "application/json", "User-Agent": "kasgate-gatekeeper/0.1"},
        )

    @classmethod
    def from_settings(
        cls,
        settings: GateKeeperSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> L1DataClient:
        return cls(
            base_url=settings.kaspa_rest_url,
            timeout_seconds=settings.http_timeout_seconds,
            max_retries=settings.http_max_retries,
            transport=transport,
            clock=clock,
        )

    async def __aenter__(self) -> L1DataClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get_json(self, path: str, *, params: dict[str, str] | None = None) -> Any:
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.get(path, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(self._retry_backoff * (2**attempt))
                    continue
                raise L1DataError(f"L1 REST request failed for {path}: {exc}") from exc

            if response.status_code == httpx.codes.NOT_FOUND:
                raise L1NotFoundError(f"L1 resource not found: {path}")

            if response.status_code in _RETRYABLE_STATUS_CODES:
                last_error = L1DataError(f"L1 REST returned HTTP {response.status_code} for {path}")
                if attempt < self._max_retries:
                    await asyncio.sleep(self._retry_backoff * (2**attempt))
                    continue
                raise last_error

            if response.status_code >= 400:
                raise L1DataError(f"L1 REST returned HTTP {response.status_code} for {path}")

            try:
                return response.json()
            except ValueError as exc:
                raise L1DataError(f"L1 REST returned invalid JSON for {path}") from exc

        raise L1DataError(f"L1 REST request failed for {path}") from last_error

    async def get_network_status(self) -> NetworkStatus:
        dag_raw, blue_raw, kaspad_raw = await asyncio.gather(
            self._get_json("/info/blockdag"),
            self._get_json("/info/virtual-chain-blue-score"),
            self._get_json("/info/kaspad"),
        )
        try:
            dag = _BlockDagReply.model_validate(dag_raw)
            blue = _BlueScoreReply.model_validate(blue_raw)
            kaspad = _KaspadReply.model_validate(kaspad_raw)
        except ValidationError as exc:
            raise L1DataError(f"invalid network status payload: {exc}") from exc

        if dag.networkName.strip().lower() not in _ALLOWED_TN10_NETWORK_NAMES:
            raise L1DataError(f"refusing non-testnet-10 network status '{dag.networkName}'; expected {TN10_NETWORK}")

        return NetworkStatus(
            network=TN10_NETWORK,
            virtual_daa_score=dag.virtualDaaScore,
            blue_score=blue.blueScore,
            block_count=dag.blockCount,
            header_count=dag.headerCount,
            difficulty=dag.difficulty,
            mempool_size=kaspad.mempoolSize,
            is_synced=kaspad.isSynced,
            sampled_at=self._clock(),
        )

    async def get_fee_estimate(self) -> FeeEstimate:
        raw = await self._get_json("/info/fee-estimate")
        try:
            parsed = _FeeEstimateReply.model_validate(raw)
        except ValidationError as exc:
            raise L1DataError(f"invalid fee-estimate payload: {exc}") from exc

        priority = parsed.priorityBucket.feerate
        normal = parsed.normalBuckets[0].feerate
        low = parsed.lowBuckets[0].feerate
        estimated_fee = max(1, math.ceil(priority * STANDARD_TX_MASS))

        return FeeEstimate(
            priority_feerate_sompi_per_mass=priority,
            normal_feerate_sompi_per_mass=normal,
            low_feerate_sompi_per_mass=low,
            estimated_tx_fee_sompi=estimated_fee,
            sampled_at=self._clock(),
        )

    async def get_address_summary(self, address: str) -> AddressSummary:
        normalized = validate_tn10_address(address)
        encoded = quote(normalized, safe=":")
        balance_raw, utxos_raw = await asyncio.gather(
            self._get_json(f"/addresses/{encoded}/balance"),
            self._get_json(f"/addresses/{encoded}/utxos"),
        )
        try:
            balance = _BalanceReply.model_validate(balance_raw)
        except ValidationError as exc:
            raise L1DataError(f"invalid address balance payload: {exc}") from exc

        if not isinstance(utxos_raw, list):
            raise L1DataError("invalid address UTXOs payload: expected JSON array")

        return AddressSummary(
            address=normalized,
            balance_sompi=balance.balance,
            utxo_count=len(utxos_raw),
            sampled_at=self._clock(),
        )

    async def get_tx_summary(self, tx_id: str) -> TxSummary:
        normalized = validate_tx_id(tx_id)
        raw = await self._get_json(
            f"/transactions/{normalized}",
            params={"inputs": "true", "outputs": "true"},
        )
        try:
            parsed = _TxReply.model_validate(raw)
        except ValidationError as exc:
            raise L1DataError(f"invalid transaction payload: {exc}") from exc

        total_output = sum(out.amount for out in parsed.outputs)
        return TxSummary(
            tx_id=normalized,
            accepted=parsed.is_accepted,
            block_time=parsed.block_time,
            inputs_count=len(parsed.inputs),
            outputs_count=len(parsed.outputs),
            total_output_sompi=total_output,
            sampled_at=self._clock(),
        )
