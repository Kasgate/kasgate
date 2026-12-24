"""KasGate Pay (KCOS-19): non-custodial payout routers for settled checkout sessions (kaspa:mainnet and testnet-10).

A router turns one verified (or TN10 demo-simulated) checkout settlement into a `PayoutRecord`:

* `DirectKasPayoutRouter` - `(KAS, kaspa)`: the buyer paid the merchant's own TN10 address on L1, so the
  payout *is* the buyer's transaction (`mode: direct_kas`, `status: settled_l1`). KasGate never holds funds. Runs on
  kaspa:mainnet and kaspa:testnet-10; a simulated (sandbox) settlement is accepted on testnet-10 only.
* `SandboxStablecoinBridgeRouter` - USDC (base, solana) and USDT (bnb, trc20, base, solana): a TN10 sandbox
  record of a 1:1 USD swap/bridge payout (`status: simulated_settled`). Nothing is sent on any stablecoin chain.

Every router refuses a network KasGate Pay does not run on; the sandbox bridge refuses everything but testnet-10.
"""

import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Final, Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

from app.settlement_verifier.kusdt_l1 import KUSDT_DECIMALS, TN10_KUSDT_COVENANT_ID

TESTNET_PAY_NETWORK: Final = "kaspa:testnet-10"
MAINNET_PAY_NETWORK: Final = "kaspa:mainnet"
PayNetwork = Literal["kaspa:testnet-10", "kaspa:mainnet"]
# The networks KasGate Pay runs on (live checkout, L1 verification and payouts).
PAY_NETWORKS: Final[frozenset[str]] = frozenset({TESTNET_PAY_NETWORK, MAINNET_PAY_NETWORK})
# Sandbox / simulated payments, demo sessions and demo stablecoin rails exist ONLY on this network.
SANDBOX_PAY_NETWORK: Final = TESTNET_PAY_NETWORK
# Backward-compatible name of the testnet-10 network (default arguments and historical records).
PAY_NETWORK: Final = TESTNET_PAY_NETWORK
DIRECT_KAS_ROUTER: Final = "direct-kas-l1"
DIRECT_KUSDT_ROUTER: Final = "direct-kusdt-l1"
SANDBOX_BRIDGE_ROUTER: Final = "tn10-sandbox-bridge"

PayoutMode = Literal["direct_kas", "direct_kusdt", "swap_bridge_1to1_usd"]
PayoutStatus = Literal["settled_l1", "simulated_settled"]

DIRECT_KAS_RAILS: Final[frozenset[tuple[str, str]]] = frozenset({("KAS", "kaspa")})
DIRECT_KUSDT_RAILS: Final[frozenset[tuple[str, str]]] = frozenset({("KUSDT", "kaspa")})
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
    """The router was asked to run on a network it does not support (or to simulate a payout outside testnet-10)."""

    def __init__(self, network: str, *, sandbox: bool = False) -> None:
        if sandbox:
            super().__init__(
                "pay_testnet_only", f"simulated KasGate Pay payouts are testnet-10 only; refusing network {network!r}"
            )
        else:
            super().__init__("pay_network_unsupported", f"KasGate Pay does not run on network {network!r}")


class UnsupportedRailError(PayoutError):
    def __init__(self, asset: str, chain: str) -> None:
        super().__init__("unsupported_rail", f"no payout router for {asset}:{chain}")


class PayoutRecord(BaseModel):
    """The payout attached to a settled KasGate Pay session (stored with the session, returned by the API)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    router: Literal["direct-kas-l1", "direct-kusdt-l1", "tn10-sandbox-bridge"]
    mode: PayoutMode
    network: PayNetwork
    payout_asset: str = Field(min_length=1, max_length=16)
    payout_chain: str = Field(min_length=1, max_length=16)
    payout_address: str = Field(min_length=1, max_length=128)
    payout_amount_usd: str = Field(pattern=r"^(0|[1-9][0-9]*)\.[0-9]{2}$")
    payout_amount_sompi: int | None = Field(default=None, ge=1)
    payout_amount_token_units: int | None = Field(default=None, ge=1)
    covenant_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    token_decimals: int | None = Field(default=None, ge=0, le=18)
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
    amount_token_units: int | None = None
    covenant_id: str | None = None
    token_decimals: int | None = None


class PayoutRouter(Protocol):
    """Produces the payout record for one settled session. Must refuse any network but testnet-10."""

    @property
    def name(self) -> str: ...

    def supports(self, asset: str, chain: str) -> bool: ...

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord: ...


def _usd(amount: Decimal) -> str:
    return format(amount.quantize(Decimal("0.01")), "f")


def as_pay_network(network: str) -> PayNetwork:
    """`network` as a PayNetwork; PayoutNetworkError for a network KasGate Pay does not run on."""
    if network not in PAY_NETWORKS:
        raise PayoutNetworkError(network)
    return cast(PayNetwork, network)


def is_sandbox_network(network: str) -> bool:
    """True only on testnet-10: the one network where sandbox / simulated / demo flows are allowed."""
    return network == SANDBOX_PAY_NETWORK


def _require_sandbox_network(network: str) -> None:
    if not is_sandbox_network(network):
        raise PayoutNetworkError(network, sandbox=True)


class DirectKasPayoutRouter:
    """`(KAS, kaspa)`: non-custodial direct L1 settlement to the merchant's own Kaspa address (mainnet or TN10)."""

    name: Final = DIRECT_KAS_ROUTER

    def supports(self, asset: str, chain: str) -> bool:
        return (asset, chain) in DIRECT_KAS_RAILS

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord:
        network = as_pay_network(evidence.network)
        if not self.supports(evidence.settlement_asset, evidence.settlement_chain):
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        if evidence.txid is not None:
            tx_ref, status = evidence.txid, "settled_l1"
        elif evidence.simulated_ref is not None:
            _require_sandbox_network(network)  # a simulated settlement never exists outside testnet-10
            tx_ref, status = evidence.simulated_ref, "simulated_settled"
        else:
            raise PayoutError("payout_evidence_missing", "a direct KAS payout needs the settling txid")
        return PayoutRecord(
            router=DIRECT_KAS_ROUTER,
            mode="direct_kas",
            network=network,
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
        _require_sandbox_network(evidence.network)
        if not self.supports(evidence.settlement_asset, evidence.settlement_chain):
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        source = evidence.txid or evidence.simulated_ref
        if source is None:
            raise PayoutError("payout_evidence_missing", "a sandbox bridge payout needs a txid or a simulation id")
        digest = hashlib.sha256(f"kasgate-pay-bridge-v1\n{evidence.session_id}\n{source}".encode()).hexdigest()
        return PayoutRecord(
            router=SANDBOX_BRIDGE_ROUTER,
            mode="swap_bridge_1to1_usd",
            network=TESTNET_PAY_NETWORK,
            payout_asset=evidence.settlement_asset,
            payout_chain=evidence.settlement_chain,
            payout_address=evidence.settlement_address,
            payout_amount_usd=_usd(evidence.amount_usd),
            payout_tx_ref=f"tn10-sandbox:{digest}",
            status="simulated_settled",
        )


class DirectKusdtPayoutRouter:
    """(KUSDT, kaspa): Testnet 10 only direct KCC-20 covenant settlement to the merchant's kaspatest: address."""

    name: Final = DIRECT_KUSDT_ROUTER

    def supports(self, asset: str, chain: str) -> bool:
        return (asset, chain) in DIRECT_KUSDT_RAILS

    async def execute(self, evidence: SettlementEvidence) -> PayoutRecord:
        if evidence.network != TESTNET_PAY_NETWORK:
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        if not self.supports(evidence.settlement_asset, evidence.settlement_chain):
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        if evidence.txid is None:
            raise PayoutError("payout_evidence_missing", "a direct kUSDT payout requires the verified L1 txid")
        if evidence.covenant_id != TN10_KUSDT_COVENANT_ID:
            raise UnsupportedRailError(evidence.settlement_asset, evidence.settlement_chain)
        units = evidence.amount_token_units
        if isinstance(units, bool) or not isinstance(units, int) or units < 1:
            raise PayoutError("invalid_token_amount", "amount_token_units must be a positive integer")
        return PayoutRecord(
            router=DIRECT_KUSDT_ROUTER,
            mode="direct_kusdt",
            network=TESTNET_PAY_NETWORK,
            payout_asset="KUSDT",
            payout_chain="kaspa",
            payout_address=evidence.settlement_address,
            payout_amount_usd=_usd(evidence.amount_usd),
            payout_amount_sompi=None,
            payout_amount_token_units=units,
            covenant_id=TN10_KUSDT_COVENANT_ID,
            token_decimals=KUSDT_DECIMALS,
            payout_tx_ref=evidence.txid,
            status="settled_l1",
        )


def default_routers() -> tuple[PayoutRouter, ...]:
    return (DirectKasPayoutRouter(), DirectKusdtPayoutRouter(), SandboxStablecoinBridgeRouter())


def select_router(asset: str, chain: str, routers: tuple[PayoutRouter, ...]) -> PayoutRouter:
    """The first router that supports (asset, chain); UnsupportedRailError otherwise."""
    for router in routers:
        if router.supports(asset, chain):
            return router
    raise UnsupportedRailError(asset, chain)


def rail_label(asset: str, chain: str) -> str:
    return f"{asset.lower()}:{chain.lower()}"
