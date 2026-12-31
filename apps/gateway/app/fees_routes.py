"""GET /v1/fees: the public fee schedule (fee schedule v2, Milestone F2-4 active). Read-only, no secrets."""

from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.config import get_settings
from app.fees import (
    FEE_MIN_SOMPI,
    HEADER_FEE_VERSION,
    KASRELAY_DIRECT_L1_MIN_SOMPI,
    KASRELAY_FEE_BPS,
    MIN_VAULT_CLOSE_SOMPI,
    PAY_DIRECT_L1_MIN_SOMPI,
    X402_DIRECT_L1_MIN_SOMPI,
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
    """null on every network (v2-only); the legacy fallback is retired."""
    v1_fallback_retirement_target: str | None
    min_fee_sompi: int = FEE_MIN_SOMPI
    direct_l1_min_sompi: int = Field(
        default=X402_DIRECT_L1_MIN_SOMPI,
        description=(
            "Clients may prefer a vault or voucher below this amount on Testnet 10; "
            "the gateway accepts direct L1 from the 0.6 KAS minimum."
        ),
    )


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
    return FeeScheduleOut(
        network=settings.kaspa_network,
        pay=PayFees(fee_bps=settings.platform_fee_bps, min_fee_sompi=settings.platform_fee_min_sompi),
        gatekeeper_402=X402Fees(
            v1_fallback_fee_bps=None,
            v1_fallback_retirement_target=None,
        ),
        kasrelay=KasRelayFees(),
        swap_spread_buffer_bps=settings.swap_max_spread_bps,
    )
