"""KasGate Pay (KCOS-19, testnet-10 only): non-custodial payout routers for settled checkout sessions.

A router turns one verified (or TN10 demo-simulated) checkout settlement into a `PayoutRecord`:

* `DirectKasPayoutRouter` - `(KAS, kaspa)`: the buyer paid the merchant's own TN10 address on L1, so the
  payout *is* the buyer's transaction (`mode: direct_kas`, `status: settled_l1`). KasGate never holds funds.
* `SandboxStablecoinBridgeRouter` - USDC (base, solana) and USDT (bnb, trc20, base, solana): a TN10 sandbox
  record of a 1:1 USD swap/bridge payout (`status: simulated_settled`). Nothing is sent on any stablecoin chain.

Every router refuses any network other than `kaspa:testnet-10`.
"""

import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

PAY_NETWORK: Final = "kaspa:testnet-10"
DIRECT_KAS_ROUTER: Final = "direct-kas-l1"
SANDBOX_BRIDGE_ROUTER: Final = "tn10-sandbox-bridge"

PayoutMode = Literal["direct_kas", "swap_bridge_1to1_usd"]
PayoutStatus = Literal["settled_l1", "simulated_settled"]

DIRECT_KAS_RAILS: Final[frozenset[tuple[str, str]]] = frozenset({("KAS", "kaspa")})
STABLECOIN_RAILS: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        ("USDC", "base"),
        ("USDC", "solana"),
        ("USDT", "bnb"),
        ("USDT", "trc20"),
        ("USDT", "base"),
        ("USDT", "solana"),
    }
)
# Canonical order for GET /v1/pay/config. usdc:solana is removed (USDC on Base is the only USDC rail); it stays in
# STABLECOIN_RAILS only so historical sessions still read and route.
SUPPORTED_RAILS: Final[tuple[str, ...]] = (
    "kas:kaspa",
    "usdc:base",
    "usdt:bnb",
    "usdt:base",
    "usdt:solana",
)


class PayoutError(Exception):
    """A payout could not be produced. `code` is a stable machine-readable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class PayoutNetworkError(PayoutError):
    """The router was asked to run on a network other than testnet-10 (mainnet is always refused)."""

    def __init__(self, network: str) -> None:
        super().__init__("pay_testnet_only", f"KasGate Pay payouts are testnet-10 only; refusing network {network!r}")


class UnsupportedRailError(PayoutError):
    def __init__(self, asset: str, chain: str) -> None:
        super().__init__("unsupported_rail", f"no payout router for {asset}:{chain}")


class PayoutRecord(BaseModel):
    """The payout attached to a settled KasGate Pay session (stored with the session, returned by the API)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    router: Literal["direct-kas-l1", "tn10-sandbox-bridge"]
    mode: PayoutMode
    network: Literal["kaspa:testnet-10"]
    payout_asset: str = Field(min_length=1, max_length=16)
    payout_chain: str = Field(min_length=1, max_length=16)
    payout_address: str = Field(min_length=1, max_length=128)
    payout_amount_usd: str = Field(pattern=r"^(0|[1-9][0-9]*)\.[0-9]{2}$")
    payout_amount_sompi: int | None = Field(default=None, ge=1)
    payout_tx_ref: str = Field(min_length=1, max_length=128)
    status: PayoutStatus


@dataclass(frozen=True)
class SettlementEvidence:
    """What the checkout proved before calling a router: the L1 txid, or a TN10 demo simulation id."""

    session_id: str
    network: str
    settlement_asset: str
    settlement_chain: str
    settlement_address: str
    amount_usd: Decimal
    quoted_sompi: int
    txid: str | None
    simulated_ref: str | None


class PayoutRouter(Protocol):
    """Produces the payout record for one settled session. Must refuse any network but testnet-10."""

    @property
    def name(self) -> str: ...

    def supports(self, asset: str, chain: str) -> bool: ...

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord: ...


def _usd(amount: Decimal) -> str:
    return format(amount.quantize(Decimal("0.01")), "f")


def _require_testnet(network: str) -> None:
    if network != PAY_NETWORK:
        raise PayoutNetworkError(network)


class DirectKasPayoutRouter:
    """`(KAS, kaspa)`: non-custodial direct L1 settlement to the merchant's own TN10 address."""

    name: Final = DIRECT_KAS_ROUTER

    def supports(self, asset: str, chain: str) -> bool:
        return (asset, chain) in DIRECT_KAS_RAILS

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord:
        _require_testnet(evidence.network)
        if not self.supports(evidence.settlement_asset, evidence.settlement_chain):
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        if evidence.txid is not None:
            tx_ref, status = evidence.txid, "settled_l1"
        elif evidence.simulated_ref is not None:
            tx_ref, status = evidence.simulated_ref, "simulated_settled"
        else:
            raise PayoutError("payout_evidence_missing", "a direct KAS payout needs the settling txid")
        return PayoutRecord(
            router=DIRECT_KAS_ROUTER,
            mode="direct_kas",
            network=PAY_NETWORK,
            payout_asset="KAS",
            payout_chain="kaspa",
            payout_address=evidence.settlement_address,
            payout_amount_usd=_usd(evidence.amount_usd),
            payout_amount_sompi=evidence.quoted_sompi,
            payout_tx_ref=tx_ref,
            status="settled_l1" if status == "settled_l1" else "simulated_settled",
        )


class SandboxStablecoinBridgeRouter:
    """USDC/USDT rails: a TN10 sandbox record of a 1:1 USD swap/bridge payout. Never moves real stablecoins."""

    name: Final = SANDBOX_BRIDGE_ROUTER

    def supports(self, asset: str, chain: str) -> bool:
        return (asset, chain) in STABLECOIN_RAILS

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord:
        _require_testnet(evidence.network)
        if not self.supports(evidence.settlement_asset, evidence.settlement_chain):
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        source = evidence.txid or evidence.simulated_ref
        if source is None:
            raise PayoutError("payout_evidence_missing", "a sandbox bridge payout needs a txid or a simulation id")
        digest = hashlib.sha256(f"kasgate-pay-bridge-v1\n{evidence.session_id}\n{source}".encode()).hexdigest()
        return PayoutRecord(
            router=SANDBOX_BRIDGE_ROUTER,
            mode="swap_bridge_1to1_usd",
            network=PAY_NETWORK,
            payout_asset=evidence.settlement_asset,
            payout_chain=evidence.settlement_chain,
            payout_address=evidence.settlement_address,
            payout_amount_usd=_usd(evidence.amount_usd),
            payout_tx_ref=f"tn10-sandbox:{digest}",
            status="simulated_settled",
        )


def default_routers() -> tuple[PayoutRouter, ...]:
    return (DirectKasPayoutRouter(), SandboxStablecoinBridgeRouter())


def select_router(asset: str, chain: str, routers: tuple[PayoutRouter, ...]) -> PayoutRouter:
    """The first router that supports (asset, chain); UnsupportedRailError otherwise."""
    for router in routers:
        if router.supports(asset, chain):
            return router
    raise UnsupportedRailError(asset, chain)


def rail_label(asset: str, chain: str) -> str:
    return f"{asset.lower()}:{chain.lower()}"
