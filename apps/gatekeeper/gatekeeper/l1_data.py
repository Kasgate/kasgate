"""Async Kaspa L1 REST data client (testnet-10 by default, mainnet opt-in) with strict Pydantic v2 models."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Final
from urllib.parse import quote

import httpx
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from gatekeeper.config import (
    DEFAULT_KASPA_REST_URL,
    MAINNET_NETWORK,
    TN10_NETWORK,
    ConfigError,
    GateKeeperSettings,
    validate_address_for_network,
    validate_kaspa_rest_url,
    validate_network,
    validate_tx_id,
)

# Typical 1-input, 2-output P2PK transaction mass in Kaspa.
STANDARD_TX_MASS = 2_036
DEFAULT_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MIN_MAX_RESPONSE_BYTES = 1024
MAX_ALLOWED_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_TOTAL_DEADLINE_SECONDS = 15.0
MAX_FEERATE_SANITY_SOMPI_PER_MASS = 1_000_000.0
MAX_ESTIMATED_FEE_SANITY_SOMPI = 100_000_000_000  # 1,000 KAS ceiling

_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_ALLOWED_TN10_NETWORK_NAMES = frozenset({"kaspa-testnet-10", "testnet-10", "kaspa:testnet-10"})
_ALLOWED_NETWORK_NAMES: Final[dict[str, frozenset[str]]] = {
    TN10_NETWORK: _ALLOWED_TN10_NETWORK_NAMES,
    MAINNET_NETWORK: frozenset({"kaspa-mainnet", "mainnet", "kaspa:mainnet"}),
}


def _parse_strict_non_negative_int(value: Any) -> int:
    """Accept an exact non-negative int or ASCII decimal digit string (never bool/float)."""
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid integer")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("integer must be non-negative")
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ValueError("expected non-negative integer or ASCII decimal string")


def _parse_strict_non_negative_float(value: Any) -> float:
    """Accept a finite non-negative int or float (never bool/str)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected finite non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError("number must be finite and non-negative")
    return result


NonNegativeInt = Annotated[int, Field(ge=0)]
NonNegativeFloat = Annotated[float, Field(ge=0.0, allow_inf_nan=False)]
_StrictWireInt = Annotated[int, BeforeValidator(_parse_strict_non_negative_int), Field(ge=0)]
_StrictWireFloat = Annotated[float, BeforeValidator(_parse_strict_non_negative_float), Field(ge=0.0)]


class L1DataError(RuntimeError):
    """Raised when the Kaspa L1 REST API fails or returns invalid data."""


class L1NotFoundError(L1DataError):
    """Raised when a requested L1 resource (such as a transaction) is not found (HTTP 404)."""


class NetworkStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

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
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    priority_feerate_sompi_per_mass: NonNegativeFloat
    normal_feerate_sompi_per_mass: NonNegativeFloat
    low_feerate_sompi_per_mass: NonNegativeFloat
    estimated_tx_fee_sompi: Annotated[int, Field(ge=1)]
    sampled_at: datetime


class AddressSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    address: str
    balance_sompi: NonNegativeInt
    utxo_count: NonNegativeInt
    sampled_at: datetime


class TxSummary(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)

    tx_id: str
    accepted: bool
    block_time: NonNegativeInt | None
    inputs_count: NonNegativeInt
    outputs_count: NonNegativeInt
    total_output_sompi: NonNegativeInt
    sampled_at: datetime


class _BlockDagReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    networkName: str
    virtualDaaScore: _StrictWireInt
    blockCount: _StrictWireInt
    headerCount: _StrictWireInt
    difficulty: _StrictWireFloat


class _BlueScoreReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    blueScore: _StrictWireInt


class _KaspadReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    mempoolSize: _StrictWireInt
    isSynced: bool


class _FeeBucket(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    feerate: _StrictWireFloat


class _FeeEstimateReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    priorityBucket: _FeeBucket
    normalBuckets: list[_FeeBucket] = Field(min_length=1)
    lowBuckets: list[_FeeBucket] = Field(min_length=1)


class _BalanceReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    balance: _StrictWireInt


class _TxOutputReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    amount: _StrictWireInt


class _TxReply(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    transaction_id: str | None = None
    is_accepted: bool = False
    block_time: _StrictWireInt | None = None
    inputs: list[Any] = Field(default_factory=list)
    outputs: list[_TxOutputReply] = Field(default_factory=list)


def _format_validation_error(label: str, exc: ValidationError) -> str:
    """Summarize Pydantic validation errors without echoing raw upstream payload values."""
    locs = ", ".join(".".join(str(part) for part in err["loc"]) or "<root>" for err in exc.errors()[:5])
    return f"invalid {label} payload ({exc.error_count()} validation error(s) at: {locs})"


def _validate_float_param(value: float, name: str, *, min_value: float, max_value: float, allow_zero: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ConfigError(f"{name} must be finite")
    if (result < min_value) or (not allow_zero and result == 0.0) or (result > max_value):
        raise ConfigError(f"{name} must be within [{min_value}, {max_value}]")
    return result


class L1DataClient:
    """Async Kaspa REST client bound to one network, with bounded retries, byte cap, and strict parsing."""

    def __init__(
        self,
        base_url: str = DEFAULT_KASPA_REST_URL,
        *,
        timeout_seconds: float = 10.0,
        total_deadline_seconds: float = DEFAULT_TOTAL_DEADLINE_SECONDS,
        max_retries: int = 2,
        retry_backoff_seconds: float = 0.25,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        allow_local_rest_url: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], datetime] | None = None,
        network: str = TN10_NETWORK,
    ) -> None:
        self._network = validate_network(network)
        validated_timeout = _validate_float_param(
            timeout_seconds, "timeout_seconds", min_value=0.0, max_value=60.0, allow_zero=False
        )
        validated_deadline = _validate_float_param(
            total_deadline_seconds, "total_deadline_seconds", min_value=0.0, max_value=120.0, allow_zero=False
        )
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0 or max_retries > 5:
            raise ConfigError("max_retries must be an integer between 0 and 5")
        validated_backoff = _validate_float_param(
            retry_backoff_seconds, "retry_backoff_seconds", min_value=0.0, max_value=10.0, allow_zero=True
        )
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes < MIN_MAX_RESPONSE_BYTES
            or max_response_bytes > MAX_ALLOWED_RESPONSE_BYTES
        ):
            raise ConfigError(
                f"max_response_bytes must be an integer between {MIN_MAX_RESPONSE_BYTES} "
                f"and {MAX_ALLOWED_RESPONSE_BYTES}"
            )
        if not isinstance(allow_local_rest_url, bool):
            raise ConfigError("allow_local_rest_url must be a boolean")

        self._base_url = validate_kaspa_rest_url(base_url, allow_local=allow_local_rest_url, network=self._network)
        self._timeout_seconds = validated_timeout
        self._total_deadline_seconds = validated_deadline
        self._max_retries = max_retries
        self._retry_backoff = validated_backoff
        self._max_response_bytes = max_response_bytes
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._network_verified = False
        self._verify_lock = asyncio.Lock()
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(self._timeout_seconds, connect=min(self._timeout_seconds, 5.0)),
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
            allow_local_rest_url=settings.allow_local_rest_url,
            transport=transport,
            clock=clock,
            network=settings.kaspa_network,
        )

    @property
    def network(self) -> str:
        """The Kaspa network this client is bound to."""
        return self._network

    async def __aenter__(self) -> L1DataClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    def _remaining_budget(self, deadline: float, path: str) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise L1DataError(f"L1 REST overall deadline exceeded for {path}")
        return remaining

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        deadline: float | None = None,
    ) -> Any:
        effective_deadline = deadline if deadline is not None else (time.monotonic() + self._total_deadline_seconds)
        last_error: Exception | None = None

        for attempt in range(self._max_retries + 1):
            remaining = self._remaining_budget(effective_deadline, path)
            per_attempt = min(self._timeout_seconds, remaining)
            attempt_timeout = httpx.Timeout(per_attempt, connect=min(per_attempt, 5.0))

            try:
                async with self._client.stream("GET", path, params=params, timeout=attempt_timeout) as response:
                    if response.status_code == httpx.codes.NOT_FOUND:
                        raise L1NotFoundError(f"L1 resource not found: {path}")

                    if response.status_code in _RETRYABLE_STATUS_CODES:
                        last_error = L1DataError(f"L1 REST returned HTTP {response.status_code} for {path}")
                        if attempt < self._max_retries:
                            sleep_for = self._retry_backoff * (2**attempt)
                            if time.monotonic() + sleep_for >= effective_deadline:
                                raise L1DataError(f"L1 REST overall deadline exceeded for {path}") from last_error
                            await asyncio.sleep(sleep_for)
                            continue
                        raise last_error

                    if response.status_code >= 400:
                        raise L1DataError(f"L1 REST returned HTTP {response.status_code} for {path}")

                    content_length_hdr = response.headers.get("content-length")
                    if content_length_hdr is not None:
                        try:
                            declared_size = int(content_length_hdr)
                        except ValueError:
                            declared_size = -1
                        if declared_size > self._max_response_bytes:
                            raise L1DataError(
                                f"L1 REST response for {path} exceeds {self._max_response_bytes} byte cap"
                            )

                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        if time.monotonic() > effective_deadline:
                            raise L1DataError(f"L1 REST overall deadline exceeded while reading {path}")
                        buf.extend(chunk)
                        if len(buf) > self._max_response_bytes:
                            raise L1DataError(
                                f"L1 REST response for {path} exceeds {self._max_response_bytes} byte cap"
                            )
            except (L1NotFoundError, L1DataError):
                raise
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt < self._max_retries:
                    sleep_for = self._retry_backoff * (2**attempt)
                    if time.monotonic() + sleep_for >= effective_deadline:
                        raise L1DataError(f"L1 REST overall deadline exceeded for {path}") from exc
                    await asyncio.sleep(sleep_for)
                    continue
                raise L1DataError(f"L1 REST request failed for {path}: {type(exc).__name__}") from exc

            try:
                return json.loads(buf.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                raise L1DataError(f"L1 REST returned invalid JSON for {path}") from exc

        raise L1DataError(f"L1 REST request failed for {path}") from last_error

    async def verify_network(self, *, _deadline: float | None = None) -> _BlockDagReply:
        """Verify the upstream REST node reports this client's configured network (fail-closed)."""
        deadline = _deadline if _deadline is not None else (time.monotonic() + self._total_deadline_seconds)
        dag_raw = await self._get_json("/info/blockdag", deadline=deadline)
        try:
            dag = _BlockDagReply.model_validate(dag_raw)
        except ValidationError as exc:
            raise L1DataError(_format_validation_error("blockdag", exc)) from exc

        if dag.networkName.strip().lower() not in _ALLOWED_NETWORK_NAMES[self._network]:
            if self._network == TN10_NETWORK:
                raise L1DataError(f"refusing non-testnet-10 network status; expected {TN10_NETWORK}")
            raise L1DataError(f"refusing non-mainnet network status; expected {self._network}")

        self._network_verified = True
        return dag

    async def _ensure_network_verified(self, deadline: float) -> None:
        if self._network_verified:
            return
        async with self._verify_lock:
            if not self._network_verified:
                await self.verify_network(_deadline=deadline)

    async def get_network_status(self) -> NetworkStatus:
        deadline = time.monotonic() + self._total_deadline_seconds
        dag, blue_raw, kaspad_raw = await asyncio.gather(
            self.verify_network(_deadline=deadline),
            self._get_json("/info/virtual-chain-blue-score", deadline=deadline),
            self._get_json("/info/kaspad", deadline=deadline),
        )
        try:
            blue = _BlueScoreReply.model_validate(blue_raw)
            kaspad = _KaspadReply.model_validate(kaspad_raw)
        except ValidationError as exc:
            raise L1DataError(_format_validation_error("network status", exc)) from exc

        return NetworkStatus(
            network=self._network,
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
        deadline = time.monotonic() + self._total_deadline_seconds
        await self._ensure_network_verified(deadline)
        raw = await self._get_json("/info/fee-estimate", deadline=deadline)
        try:
            parsed = _FeeEstimateReply.model_validate(raw)
        except ValidationError as exc:
            raise L1DataError(_format_validation_error("fee-estimate", exc)) from exc

        priority = parsed.priorityBucket.feerate
        normal = parsed.normalBuckets[0].feerate
        low = parsed.lowBuckets[0].feerate
        for rate in (priority, normal, low):
            if not math.isfinite(rate) or rate > MAX_FEERATE_SANITY_SOMPI_PER_MASS:
                raise L1DataError("fee-estimate feerate exceeds sanity ceiling")

        try:
            product = priority * STANDARD_TX_MASS
            if not math.isfinite(product):
                raise L1DataError("fee-estimate calculation overflowed")
            estimated_fee = max(1, math.ceil(product))
        except (OverflowError, ValueError) as exc:
            raise L1DataError("fee-estimate calculation overflowed") from exc

        if estimated_fee > MAX_ESTIMATED_FEE_SANITY_SOMPI:
            raise L1DataError("estimated transaction fee exceeds sanity ceiling")

        return FeeEstimate(
            priority_feerate_sompi_per_mass=priority,
            normal_feerate_sompi_per_mass=normal,
            low_feerate_sompi_per_mass=low,
            estimated_tx_fee_sompi=estimated_fee,
            sampled_at=self._clock(),
        )

    async def get_address_summary(self, address: str) -> AddressSummary:
        normalized = validate_address_for_network(address, self._network)
        deadline = time.monotonic() + self._total_deadline_seconds
        await self._ensure_network_verified(deadline)
        encoded = quote(normalized, safe=":")
        balance_raw, utxos_raw = await asyncio.gather(
            self._get_json(f"/addresses/{encoded}/balance", deadline=deadline),
            self._get_json(f"/addresses/{encoded}/utxos", deadline=deadline),
        )
        try:
            balance = _BalanceReply.model_validate(balance_raw)
        except ValidationError as exc:
            raise L1DataError(_format_validation_error("address balance", exc)) from exc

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
        deadline = time.monotonic() + self._total_deadline_seconds
        await self._ensure_network_verified(deadline)
        raw = await self._get_json(
            f"/transactions/{normalized}",
            params={"inputs": "true", "outputs": "true"},
            deadline=deadline,
        )
        try:
            parsed = _TxReply.model_validate(raw)
        except ValidationError as exc:
            raise L1DataError(_format_validation_error("transaction", exc)) from exc

        if parsed.transaction_id is not None:
            try:
                returned_tx_id = validate_tx_id(parsed.transaction_id)
            except ConfigError as exc:
                raise L1DataError("upstream transaction payload returned malformed transaction_id") from exc
            if returned_tx_id != normalized:
                raise L1DataError("upstream transaction payload transaction_id does not match requested tx_id")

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
