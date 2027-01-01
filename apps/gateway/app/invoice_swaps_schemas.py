"""Strict Pydantic v2 schemas for external invoice swaps (/v1/invoice-swaps)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

InvoiceSwapSource = Literal["web", "mcp", "x402"]
InvoiceSwapChain = Literal["base", "bnb", "solana"]
InvoiceSwapAsset = Literal["USDC", "USDT"]
InvoiceSwapStatus = Literal[
    "creating",
    "awaiting_payment",
    "confirming",
    "exchanging",
    "sending",
    "delivered",
    "refund_pending",
    "refunded",
    "needs_review",
    "expired",
    "cancelled",
]
TestScenario = Literal[
    "success",
    "expired",
    "underpaid",
    "overpaid",
    "refunded",
    "stuck",
    "compliance",
    "late_delivery",
]


class StrictInvoiceModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class InvoiceSwapRailInfo(StrictInvoiceModel):
    rail: str
    chain: InvoiceSwapChain
    asset: InvoiceSwapAsset
    decimals: int = Field(ge=1, le=18)
    x402_supported: bool = False


class InvoiceSwapLimitsInfo(StrictInvoiceModel):
    min_payment_usd: str
    min_payment_usd_exclusive: bool
    max_payment_usd: str
    min_deposit_kas: str | None
    daily_recipient_cap_usd: str
    daily_global_cap_usd: str
    min_invoice_ttl_seconds: int
    max_quote_ttl_seconds: int
    send_close_buffer_seconds: int
    platform_fee_bps: int = 0


class InvoiceSwapConfigResponse(StrictInvoiceModel):
    enabled: bool
    kill_switch_active: bool
    simulated: bool
    network: str
    rails: list[InvoiceSwapRailInfo]
    limits: InvoiceSwapLimitsInfo


class InvoiceSwapQuoteRequest(StrictInvoiceModel):
    chain: str = Field(min_length=1, max_length=32)
    asset: str = Field(min_length=1, max_length=32)
    recipient_address: str = Field(min_length=1, max_length=128)
    amount: str = Field(min_length=1, max_length=64)
    invoice_expires_at: datetime
    refund_address: str = Field(min_length=1, max_length=128)
    invoice_reference: str | None = Field(default=None, max_length=256)
    memo: str | None = Field(default=None, max_length=128)
    destination_tag: str | None = Field(default=None, max_length=128)
    call_data: str | None = Field(default=None, max_length=1024)
    source: InvoiceSwapSource = "web"
    test_scenario: str | None = Field(default=None, max_length=32)

    @field_validator("invoice_expires_at")
    @classmethod
    def _require_tz(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("invoice_expires_at must include a timezone offset")
        return v


class InvoiceSwapQuoteResponse(StrictInvoiceModel):
    quote_id: UUID
    network: str
    source: InvoiceSwapSource
    rail: str
    chain: InvoiceSwapChain
    asset: InvoiceSwapAsset
    recipient_address: str
    output_amount: str
    output_amount_atomic: str
    output_decimals: int
    refund_address: str
    deposit_amount_sompi: int = Field(gt=0)
    deposit_amount_kas: str
    platform_fee_sompi: int = 0
    platform_fee_kas: str = "0"
    total_buyer_sompi: int = Field(gt=0)
    total_buyer_kas: str
    oracle_kas_usd: str
    spread_bps: int = Field(ge=0)
    quote_expires_at: datetime
    send_expires_at: datetime
    invoice_expires_at: datetime
    simulated: bool
    duplicate_warning: bool = False
    disclosure: str = (
        "Our swap partner will send the exact amount directly to the store. KasGate never holds your funds."
    )


class InvoiceSwapPaymentCreateRequest(StrictInvoiceModel):
    quote_id: UUID
    max_total_kas: Decimal = Field(gt=0)
    confirmed: Literal[True]
    store_domain: str | None = Field(default=None, max_length=253)
    outreach_opt_in: bool = False


class InvoiceSwapSubmitTxRequest(StrictInvoiceModel):
    txid: Annotated[str, Field(pattern=r"^[0-9a-fA-F]{64}$")]


class InvoiceSwapPaymentResponse(StrictInvoiceModel):
    payment_id: UUID
    quote_id: UUID
    network: str
    source: InvoiceSwapSource
    rail: str
    chain: InvoiceSwapChain
    asset: InvoiceSwapAsset
    recipient_address: str
    output_amount: str
    output_amount_atomic: str
    output_decimals: int
    refund_address: str
    deposit_address: str | None = None
    deposit_amount_sompi: int
    deposit_amount_kas: str
    platform_fee_sompi: int = 0
    platform_fee_kas: str = "0"
    total_buyer_sompi: int
    total_buyer_kas: str
    oracle_kas_usd: str
    spread_bps: int
    status: InvoiceSwapStatus
    late_delivery: bool = False
    excess_payout: bool = False
    delayed: bool = False
    buyer_kas_txid: str | None = None
    payout_tx_hash: str | None = None
    payout_output_index: int | None = None
    actual_output_atomic: str | None = None
    refund_txid: str | None = None
    refund_amount_sompi: int | None = None
    refund_amount_kas: str | None = None
    quote_expires_at: datetime
    send_expires_at: datetime
    invoice_expires_at: datetime
    unpaid_expires_at: datetime
    settled_at: datetime | None = None
    simulated: bool
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime


class InvoiceSwapAmountLimitDetail(StrictInvoiceModel):
    min_payment_usd: str
    min_payment_usd_exclusive: bool
    max_payment_usd: str
    min_deposit_kas: str | None = None
    max_deposit_kas: str | None = None
    daily_recipient_cap_usd: str | None = None
    daily_global_cap_usd: str | None = None


class InvoiceSwapErrorBody(StrictInvoiceModel):
    error: str
    message: str
    detail: InvoiceSwapAmountLimitDetail | None = None
