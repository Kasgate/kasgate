"""GET /v1/fees: the public fee schedule (fee schedule v2, Milestone F2-4 active). Read-only, no secrets."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.config import get_settings
from app.fees import (
    FEE_MIN_SOMPI,
    HEADER_FEE_VERSION,
    KASRELAY_DIRECT_L1_MIN_SOMPI,
    KASRELAY_FEE_BPS,
    MAINNET_NETWORK,
    MIN_VAULT_CLOSE_SOMPI,
    PAY_DIRECT_L1_MIN_SOMPI,
    V1_FALLBACK_RETIREMENT_DATE,
    X402_DIRECT_L1_MIN_SOMPI,
    X402_FEE_BPS_V1,
    X402_FEE_BPS_V2,
)

router = APIRouter(tags=["public"])


class PayFees(BaseModel):
    fee_bps: int
    """Active KasGate Pay rate (0 = launch tier: no fee and no fee output)."""
    default_fee_bps: int = 75
    min_fee_sompi: int
    direct_l1_min_sompi: int = PAY_DIRECT_L1_MIN_SOMPI


class X402Fees(BaseModel):
    fee_version_header: str = HEADER_FEE_VERSION
    v2_fee_bps: int = X402_FEE_BPS_V2
    v1_fallback_fee_bps: int | None
    """150 on testnet-10 while the legacy fallback exists; null on mainnet (v2-only)."""
    v1_fallback_retirement_target: str | None
    min_fee_sompi: int = FEE_MIN_SOMPI
    direct_l1_min_sompi: int = X402_DIRECT_L1_MIN_SOMPI


class KasRelayFees(BaseModel):
    fee_bps: int = KASRELAY_FEE_BPS
    min_fee_sompi: int = FEE_MIN_SOMPI
    direct_l1_min_sompi: int = KASRELAY_DIRECT_L1_MIN_SOMPI
    status: Literal["active"] = "active"


class FeeScheduleOut(BaseModel):
    network: str
    pay: PayFees
    gatekeeper_402: X402Fees
    kasrelay: KasRelayFees
    min_vault_close_sompi: int = MIN_VAULT_CLOSE_SOMPI
    network_fee: Literal["pass_through_at_cost"] = "pass_through_at_cost"
    swap_spread: Literal["itemized_separately"] = "itemized_separately"
    swap_spread_buffer_bps: int


@router.get("/v1/fees", response_model=FeeScheduleOut, summary="Public fee schedule")
async def fee_schedule() -> FeeScheduleOut:
    settings = get_settings()
    mainnet = settings.kaspa_network == MAINNET_NETWORK
    return FeeScheduleOut(
        network=settings.kaspa_network,
        pay=PayFees(fee_bps=settings.platform_fee_bps, min_fee_sompi=settings.platform_fee_min_sompi),
        gatekeeper_402=X402Fees(
            v1_fallback_fee_bps=None if mainnet else X402_FEE_BPS_V1,
            v1_fallback_retirement_target=None if mainnet else V1_FALLBACK_RETIREMENT_DATE,
        ),
        kasrelay=KasRelayFees(),
        swap_spread_buffer_bps=settings.swap_max_spread_bps,
    )
