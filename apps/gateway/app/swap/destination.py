"""Destination-chain verification of a stablecoin settlement's merchant payout (Wave 4C).

Before a settlement is marked ``finished``, its Receipt v2 is signed or ``pay.stablecoin_settled`` is queued, the
provider's ``merchant_stablecoin_tx_hash`` is proven on the destination chain through ``app.settlement_verifier``:

* ``base:usdc`` -> ``BaseUsdcVerifier`` (rail label ``base_usdc``, USDC on Base, EVM JSON-RPC);
* ``tron:usdt`` -> ``TronUsdtVerifier`` (rail label ``tron_trc20_usdt``, USDT on TRC20, solidified Tron HTTP API);
* testnet-10 mock mode -> ``MockDestinationVerifier`` (rail label ``mock``) fed by the ``MockSwapProvider``'s
  simulated payouts, so TN10 runs the exact same proof path without touching a real chain.

``RailDestinationVerifier.check`` never raises. It answers ``verified`` only when the verifier proved the transfer
AND the proof agrees with the stored settlement: the transaction hash, the exact token contract, the merchant's payout
address and an amount at least the invoice (6-decimal atomic units, rounded up), with enough confirmations.
Otherwise it answers ``pending`` (not mined / not confirmed yet, RPC trouble, a rail with no configured verifier: the
settlement stays in flight and is retried) or ``rejected`` (reverted / failed transaction, wrong recipient, wrong
token, underpaid, malformed hash: the settlement fails closed).

Live verifiers are configured from the environment (``app/config.py`` is owned elsewhere):
``SWAP_DEST_BASE_RPC_URL``, ``SWAP_DEST_TRON_API_URL``, ``SWAP_DEST_TRON_API_KEY`` (optional TronGrid key, never
logged), ``SWAP_DEST_BASE_MIN_CONFIRMATIONS`` and ``SWAP_DEST_TRON_MIN_CONFIRMATIONS`` (default 12). A rail without a
URL has no verifier, so its settlements can never finish (fail closed).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol, runtime_checkable

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.config import Settings
from app.settlement_verifier import (
    BASE_USDC_CONTRACT,
    BASE_USDC_DECIMALS,
    BASE_USDC_RAIL,
    BASE_USDT_CONTRACT,
    BASE_USDT_DECIMALS,
    BASE_USDT_RAIL,
    BNB_USDT_CONTRACT,
    BNB_USDT_DECIMALS,
    BNB_USDT_RAIL,
    DEFAULT_MIN_CONFIRMATIONS,
    DEFAULT_SOLANA_MIN_CONFIRMATIONS,
    MOCK_RAIL,
    SOLANA_USDT_DECIMALS,
    SOLANA_USDT_MINT,
    SOLANA_USDT_RAIL,
    TRON_MAINNET_GENESIS_BLOCK_ID,
    TRON_USDT_CONTRACT,
    TRON_USDT_DECIMALS,
    TRON_USDT_RAIL,
    BaseUsdcVerifier,
    BaseUsdtVerifier,
    BnbUsdtVerifier,
    DestinationArrivalProof,
    DestinationVerifier,
    HttpxJsonRpcTransport,
    HttpxTronTransport,
    MockDestinationVerifier,
    SettlementVerificationError,
    SolanaUsdtVerifier,
    TronUsdtVerifier,
    decimal_to_atomic,
)
from app.settlement_verifier.mock import MOCK_TOKEN_CONTRACT
from app.swap.binding import MalformedPayoutHashError, canonical_payout_hash
from app.swap.types import PROVIDER_MOCK, StablecoinRail, SwapOrderResult

logger = logging.getLogger("kasgate.swap.destination")

# Our rail -> the settlement_verifier rail label and token contract a live verifier must use.
RAIL_VERIFIER_LABELS: Final[dict[StablecoinRail, str]] = {
    StablecoinRail.BASE_USDC: BASE_USDC_RAIL,
    StablecoinRail.BASE_USDT: BASE_USDT_RAIL,
    StablecoinRail.BNB_USDT: BNB_USDT_RAIL,
    StablecoinRail.SOLANA_USDT: SOLANA_USDT_RAIL,
    StablecoinRail.TRON_USDT: TRON_USDT_RAIL,
}
RAIL_TOKEN_CONTRACTS: Final[dict[StablecoinRail, str]] = {
    StablecoinRail.BASE_USDC: BASE_USDC_CONTRACT,
    StablecoinRail.BASE_USDT: BASE_USDT_CONTRACT,
    StablecoinRail.BNB_USDT: BNB_USDT_CONTRACT,
    StablecoinRail.SOLANA_USDT: SOLANA_USDT_MINT,
    StablecoinRail.TRON_USDT: TRON_USDT_CONTRACT,
}
RAIL_TOKEN_DECIMALS: Final[dict[StablecoinRail, int]] = {
    StablecoinRail.BASE_USDC: BASE_USDC_DECIMALS,
    StablecoinRail.BASE_USDT: BASE_USDT_DECIMALS,
    StablecoinRail.BNB_USDT: BNB_USDT_DECIMALS,
    StablecoinRail.SOLANA_USDT: SOLANA_USDT_DECIMALS,
    StablecoinRail.TRON_USDT: TRON_USDT_DECIMALS,
}
DESTINATION_HTTP_TIMEOUT_SECONDS: Final = 15.0
MAX_MIN_CONFIRMATIONS: Final = 10_000

UNCONFIGURED: Final = "destination_verifier_unconfigured"
VERIFIER_ERROR: Final = "destination_verifier_error"
# Reasons that may clear on a later poll (not mined yet, not confirmed yet, RPC / configuration trouble): the
# settlement stays in flight. Every other failure reason is a hard mismatch and fails the settlement closed.
TRANSIENT_REASONS: Final = frozenset(
    {
        "tx_not_found",
        "insufficient_confirmations",
        "rpc_timeout",
        "rpc_unavailable",
        "rpc_error",
        "block_ahead_of_head",
        "malformed_reply",
        "malformed_status",
        "response_too_large",
        "chain_id_mismatch",
        "genesis_mismatch",
        UNCONFIGURED,
        VERIFIER_ERROR,
    }
)

_TRUE: Final = frozenset({"1", "true", "yes", "on"})
_FALSE: Final = frozenset({"0", "false", "no", "off"})


class DestinationOutcome(StrEnum):
    VERIFIED = "verified"
    PENDING = "pending"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class DestinationCheck:
    """The verdict on one payout hash: ``reason`` names the failed check (None when verified)."""

    outcome: DestinationOutcome
    reason: str | None = None
    proof: DestinationArrivalProof | None = None

    @property
    def verified(self) -> bool:
        return self.outcome is DestinationOutcome.VERIFIED


@runtime_checkable
class SettlementDestinationVerifier(Protocol):
    """Rail-dispatching destination verification of a settlement's merchant payout (never raises)."""

    async def check(
        self,
        *,
        rail: StablecoinRail,
        provider: str,
        tx_hash: str,
        recipient: str,
        amount_usd: Decimal,
        reported: SwapOrderResult | None = None,
    ) -> DestinationCheck: ...


def normalize_payout_hash(value: str, rail: StablecoinRail | None = None) -> str:
    """Normalize a payout hash: EVM/Tron 64-hex hashes strip 0x and lower-case; Solana Base58 is exact."""
    text = value.strip()
    if rail is StablecoinRail.SOLANA_USDT:
        return text
    raw = text[2:] if text[:2] in ("0x", "0X") else text
    if len(raw) == 64 and all(c in "0123456789abcdefABCDEF" for c in raw):
        return raw.lower()
    return text


def _same_recipient(rail: StablecoinRail, stored: str, proven: str) -> bool:
    """EVM addresses compare case-insensitively (EIP-55 is only a checksum); Base58 (Solana / Tron) compares exactly."""
    if rail in (StablecoinRail.BASE_USDC, StablecoinRail.BASE_USDT, StablecoinRail.BNB_USDT):
        return stored.strip().lower() == proven.strip().lower()
    return stored.strip() == proven.strip()


def _pending(reason: str, proof: DestinationArrivalProof | None = None) -> DestinationCheck:
    return DestinationCheck(DestinationOutcome.PENDING, reason, proof)


def _rejected(reason: str, proof: DestinationArrivalProof | None = None) -> DestinationCheck:
    return DestinationCheck(DestinationOutcome.REJECTED, reason, proof)


class RailDestinationVerifier:
    """Dispatches a settlement's payout check to the ``DestinationVerifier`` of its rail and judges the proof."""

    is_mock: bool = False

    def __init__(
        self,
        verifiers: Mapping[StablecoinRail, DestinationVerifier],
        *,
        token_contracts: Mapping[StablecoinRail, str],
        rail_labels: Mapping[StablecoinRail, str],
        token_decimals: Mapping[StablecoinRail, int] | None = None,
        min_confirmations: Mapping[StablecoinRail, int] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        for rail, verifier in verifiers.items():
            if verifier.rail != rail_labels[rail]:
                raise ValueError(f"the {rail.value} destination verifier must use rail {rail_labels[rail]!r}")
        self._verifiers = dict(verifiers)
        self._tokens = {rail: token.strip().lower() for rail, token in token_contracts.items()}
        self._labels = dict(rail_labels)
        self._decimals = dict(RAIL_TOKEN_DECIMALS) if token_decimals is None else dict(token_decimals)
        self._min_confirmations = dict.fromkeys(StablecoinRail, DEFAULT_MIN_CONFIRMATIONS)
        if min_confirmations is not None:
            for rail, minimum in min_confirmations.items():
                if not 1 <= minimum <= MAX_MIN_CONFIRMATIONS:
                    raise ValueError(f"min confirmations of {rail.value} must be in [1, {MAX_MIN_CONFIRMATIONS}]")
                self._min_confirmations[rail] = minimum
        self._owned_client = http_client

    @property
    def configured_rails(self) -> frozenset[StablecoinRail]:
        return frozenset(self._verifiers)

    def verifier_for(self, rail: StablecoinRail) -> DestinationVerifier | None:
        return self._verifiers.get(rail)

    async def aclose(self) -> None:
        """Close the HTTP client this verifier owns (live mode); a shared or absent client is left alone."""
        if self._owned_client is not None:
            client, self._owned_client = self._owned_client, None
            await client.aclose()

    async def check(
        self,
        *,
        rail: StablecoinRail,
        provider: str,
        tx_hash: str,
        recipient: str,
        amount_usd: Decimal,
        reported: SwapOrderResult | None = None,
    ) -> DestinationCheck:
        verifier = self._verifiers.get(rail)
        if verifier is None:
            return _pending(UNCONFIGURED)
        try:
            expected = decimal_to_atomic(amount_usd, decimals=self._decimals[rail], rounding="up")
        except SettlementVerificationError as exc:
            return _rejected(exc.code)
        minimum = self._min_confirmations[rail]
        try:
            proof = await verifier.verify_arrival(
                tx_hash=tx_hash,
                merchant_destination_address=recipient,
                expected_amount_atomic=expected,
                min_confirmations=minimum,
            )
        except Exception as exc:  # a DestinationVerifier must not raise; one that does is treated as unavailable
            logger.warning("%s destination verifier raised %s for %s", rail.value, type(exc).__name__, tx_hash[:80])
            return _pending(VERIFIER_ERROR)
        return self._judge(rail, proof, tx_hash=tx_hash, recipient=recipient, expected=expected, minimum=minimum)

    def _judge(
        self,
        rail: StablecoinRail,
        proof: object,
        *,
        tx_hash: str,
        recipient: str,
        expected: int,
        minimum: int,
    ) -> DestinationCheck:
        if not isinstance(proof, DestinationArrivalProof):
            return _pending(VERIFIER_ERROR)
        if not proof.verified or proof.failure_reason is not None:
            reason = proof.failure_reason or "unverified"
            return _pending(reason, proof) if reason in TRANSIENT_REASONS else _rejected(reason, proof)
        # Defence in depth: the verifier said yes, so its proof must match the stored settlement field by field.
        if proof.rail != self._labels[rail]:
            return _rejected("wrong_rail", proof)
        if normalize_payout_hash(proof.tx_hash, rail) != normalize_payout_hash(tx_hash, rail):
            return _rejected("tx_hash_mismatch", proof)
        if proof.token_contract.strip().lower() != self._tokens[rail]:
            return _rejected("wrong_token_contract", proof)
        if not _same_recipient(rail, recipient, proof.recipient):
            return _rejected("wrong_recipient", proof)
        if proof.amount_atomic < expected:
            return _rejected("underpaid", proof)
        if proof.confirmations < minimum:
            return _pending("insufficient_confirmations", proof)
        return DestinationCheck(DestinationOutcome.VERIFIED, None, proof)


class Tn10MockDestinationVerifier(RailDestinationVerifier):
    """Testnet-10 mock mode: both rails go to one ``MockDestinationVerifier``.

    The ``MockSwapProvider`` never pays anyone, so the payout it reports is recorded as a mock arrival (its reported
    payout address and exact payout amount, ``DEFAULT_MIN_CONFIRMATIONS`` confirmations) right before the check; the
    check itself then runs the full ``MockDestinationVerifier`` rules against the STORED settlement fields. Payouts of
    any other provider are never recorded here, so they stay unverified. Never built on kaspa:mainnet.
    """

    is_mock = True

    def __init__(self, mock: MockDestinationVerifier | None = None) -> None:
        self.mock = mock or MockDestinationVerifier()
        super().__init__(
            dict.fromkeys(StablecoinRail, self.mock),
            token_contracts=dict.fromkeys(StablecoinRail, MOCK_TOKEN_CONTRACT),
            rail_labels=dict.fromkeys(StablecoinRail, MOCK_RAIL),
            token_decimals=dict.fromkeys(StablecoinRail, BASE_USDC_DECIMALS),
        )

    def record_mock_payout(self, reported: SwapOrderResult) -> None:
        if reported.merchant_stablecoin_tx_hash is None:
            return
        try:
            # The canonical spelling of the rail: the same one the check looks up (pay_routes canonicalizes too).
            self.mock.register_arrival(
                tx_hash=canonical_payout_hash(reported.rail, reported.merchant_stablecoin_tx_hash),
                recipient=reported.payout_address,
                amount_atomic=decimal_to_atomic(
                    reported.expected_payout_amount, decimals=self._decimals[reported.rail], rounding="up"
                ),
                confirmations=DEFAULT_MIN_CONFIRMATIONS,
            )
        except (SettlementVerificationError, MalformedPayoutHashError) as exc:
            # A malformed or conflicting mock payout is not recorded; the check below then decides (fail closed).
            reason = exc.code if isinstance(exc, SettlementVerificationError) else str(exc)
            logger.warning("mock payout of swap order %s not recorded: %s", reported.swap_order_id, reason)

    async def check(
        self,
        *,
        rail: StablecoinRail,
        provider: str,
        tx_hash: str,
        recipient: str,
        amount_usd: Decimal,
        reported: SwapOrderResult | None = None,
    ) -> DestinationCheck:
        if provider == PROVIDER_MOCK and reported is not None and reported.provider == PROVIDER_MOCK:
            self.record_mock_payout(reported)
        return await super().check(
            rail=rail, provider=provider, tx_hash=tx_hash, recipient=recipient, amount_usd=amount_usd, reported=reported
        )


class DestinationEnv(BaseModel):
    """Live destination-verifier endpoints, read from the environment (strict, frozen)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    base_rpc_url: str | None = Field(default=None, min_length=1, max_length=2048)
    bnb_rpc_url: str | None = Field(default=None, min_length=1, max_length=2048)
    solana_rpc_url: str | None = Field(default=None, min_length=1, max_length=2048)
    tron_api_url: str | None = Field(default=None, min_length=1, max_length=2048)
    tron_api_key: SecretStr | None = None
    base_min_confirmations: int = Field(default=DEFAULT_MIN_CONFIRMATIONS, ge=1, le=MAX_MIN_CONFIRMATIONS)
    bnb_min_confirmations: int = Field(default=DEFAULT_MIN_CONFIRMATIONS, ge=1, le=MAX_MIN_CONFIRMATIONS)
    solana_min_confirmations: int = Field(default=DEFAULT_SOLANA_MIN_CONFIRMATIONS, ge=1, le=MAX_MIN_CONFIRMATIONS)
    tron_min_confirmations: int = Field(default=DEFAULT_MIN_CONFIRMATIONS, ge=1, le=MAX_MIN_CONFIRMATIONS)


def env_text(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name, "").strip()
    return value or None


def env_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = env_text(environ, name)
    if raw is None:
        return default
    if not raw.isdigit():
        raise ValueError(f"{name} must be a positive integer")
    return int(raw)


def env_flag(environ: Mapping[str, str], name: str, default: bool) -> bool:
    """A boolean environment flag (1/true/yes/on, 0/false/no/off); anything else refuses to start."""
    raw = env_text(environ, name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise ValueError(f"{name} must be a boolean (true/false)")


def destination_env(environ: Mapping[str, str] | None = None) -> DestinationEnv:
    env = os.environ if environ is None else environ
    key = env_text(env, "SWAP_DEST_TRON_API_KEY")
    return DestinationEnv(
        base_rpc_url=env_text(env, "SWAP_DEST_BASE_RPC_URL"),
        bnb_rpc_url=env_text(env, "SWAP_DEST_BNB_RPC_URL") or env_text(env, "SWAP_DEST_BSC_RPC_URL"),
        solana_rpc_url=env_text(env, "SWAP_DEST_SOLANA_RPC_URL"),
        tron_api_url=env_text(env, "SWAP_DEST_TRON_API_URL"),
        tron_api_key=None if key is None else SecretStr(key),
        base_min_confirmations=env_int(env, "SWAP_DEST_BASE_MIN_CONFIRMATIONS", DEFAULT_MIN_CONFIRMATIONS),
        bnb_min_confirmations=env_int(env, "SWAP_DEST_BNB_MIN_CONFIRMATIONS", DEFAULT_MIN_CONFIRMATIONS),
        solana_min_confirmations=env_int(env, "SWAP_DEST_SOLANA_MIN_CONFIRMATIONS", DEFAULT_SOLANA_MIN_CONFIRMATIONS),
        tron_min_confirmations=env_int(env, "SWAP_DEST_TRON_MIN_CONFIRMATIONS", DEFAULT_MIN_CONFIRMATIONS),
    )


def build_live_destination_verifier(
    env: DestinationEnv, *, http_client: httpx.AsyncClient | None = None
) -> RailDestinationVerifier:
    """Base USDC + TRC20 USDT verifiers for the rails whose endpoint is configured (the others stay unconfigured)."""
    owned = http_client is None
    client = http_client or httpx.AsyncClient(timeout=DESTINATION_HTTP_TIMEOUT_SECONDS, follow_redirects=False)
    verifiers: dict[StablecoinRail, DestinationVerifier] = {}
    if env.base_rpc_url is not None:
        try:
            verifiers[StablecoinRail.BASE_USDC] = BaseUsdcVerifier(
                HttpxJsonRpcTransport(env.base_rpc_url, client=client)
            )
        except SettlementVerificationError as exc:
            logger.error("SWAP_DEST_BASE_RPC_URL is unusable (%s): base:usdc payouts cannot be verified", exc.code)
        try:
            verifiers[StablecoinRail.BASE_USDT] = BaseUsdtVerifier(
                HttpxJsonRpcTransport(env.base_rpc_url, client=client)
            )
        except SettlementVerificationError as exc:
            logger.error("SWAP_DEST_BASE_RPC_URL is unusable (%s): base:usdt payouts cannot be verified", exc.code)
    if env.bnb_rpc_url is not None:
        try:
            verifiers[StablecoinRail.BNB_USDT] = BnbUsdtVerifier(
                HttpxJsonRpcTransport(env.bnb_rpc_url, client=client)
            )
        except SettlementVerificationError as exc:
            logger.error("SWAP_DEST_BNB_RPC_URL is unusable (%s): bnb:usdt payouts cannot be verified", exc.code)
    if env.solana_rpc_url is not None:
        try:
            verifiers[StablecoinRail.SOLANA_USDT] = SolanaUsdtVerifier(
                HttpxJsonRpcTransport(env.solana_rpc_url, client=client)
            )
        except SettlementVerificationError as exc:
            logger.error("SWAP_DEST_SOLANA_RPC_URL is unusable (%s): solana:usdt payouts cannot be verified", exc.code)
    if env.tron_api_url is not None:
        key = None if env.tron_api_key is None else env.tron_api_key.get_secret_value()
        try:
            verifiers[StablecoinRail.TRON_USDT] = TronUsdtVerifier(
                HttpxTronTransport(env.tron_api_url, client=client, api_key=key),
                expected_genesis_block_id=TRON_MAINNET_GENESIS_BLOCK_ID,
            )
        except SettlementVerificationError as exc:
            logger.error("SWAP_DEST_TRON_API_URL is unusable (%s): tron:usdt payouts cannot be verified", exc.code)
    for rail in StablecoinRail:
        if rail not in verifiers:
            logger.warning("no destination verifier for %s: its stablecoin settlements cannot finish", rail.value)
    return RailDestinationVerifier(
        verifiers,
        token_contracts=RAIL_TOKEN_CONTRACTS,
        rail_labels=RAIL_VERIFIER_LABELS,
        min_confirmations={
            StablecoinRail.BASE_USDC: env.base_min_confirmations,
            StablecoinRail.BASE_USDT: env.base_min_confirmations,
            StablecoinRail.BNB_USDT: env.bnb_min_confirmations,
            StablecoinRail.SOLANA_USDT: env.solana_min_confirmations,
            StablecoinRail.TRON_USDT: env.tron_min_confirmations,
        },
        http_client=client if owned else None,
    )


def build_destination_verifier(
    settings: Settings, *, http_client: httpx.AsyncClient | None = None, environ: Mapping[str, str] | None = None
) -> RailDestinationVerifier:
    """Mock mode on testnet-10: ``Tn10MockDestinationVerifier``. Otherwise the live Base / Tron verifiers (an HTTP
    client is created and owned by the verifier when none is passed; close it with ``aclose``)."""
    if settings.swap_provider_mode == "mock" and settings.kaspa_network == "kaspa:testnet-10":
        return Tn10MockDestinationVerifier()
    return build_live_destination_verifier(destination_env(environ), http_client=http_client)
