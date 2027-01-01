import enum
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.ext.asyncio import AsyncAttrs
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(AsyncAttrs, DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


# kasgate-private-402-v1: non-hardened derivation indexes are 0..2^31-1.
PRIVATE_HD_INDEX_MAX = 2**31 - 1

PAYMENT_SCHEME_KASPA_EXACT_V1 = "kaspa-exact-v1"
PAYMENT_SCHEME_K402 = "k402-kaspa-utxo"
# x402 scheme `exact` + extra.binding `kaspa-exact-v2` (community kaspa-x402, standard-native profile).
PAYMENT_SCHEME_KASPA_EXACT_V2 = "kaspa-exact-v2"
PAYMENT_SCHEME_KNOWN_SQL = "payment_scheme IN ('kaspa-exact-v1', 'k402-kaspa-utxo', 'kaspa-exact-v2')"
EXACT_V2_IDENTIFIERS_SQL = (
    "(payment_scheme = 'kaspa-exact-v2') = (payment_identifier IS NOT NULL) "
    "AND (payment_scheme = 'kaspa-exact-v2') = (request_hash IS NOT NULL)"
)
TREASURY_SPLIT_SQL = (
    "payment_scheme = 'kaspa-exact-v2' OR "
    "(fee_amount_sompi > 0 AND treasury_address IS NOT NULL AND payment_nonce IS NOT NULL)"
)


def _sql_list(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


# Failed-delivery auto-credit (CONTRACT v2.14). A /p settlement records how its LAST delivery ended:
# `pending` is written with the settlement (and again by every redelivery claim) BEFORE the upstream is called,
# `delivered` / `failed` after it answered. `credited` is terminal: the failure became prepaid credit. NULL = no
# delivery outcome (prepaid deposits, rows from before 0009): never credited.
DELIVERY_PENDING = "pending"
DELIVERY_DELIVERED = "delivered"
DELIVERY_FAILED = "failed"
DELIVERY_CREDITED = "credited"
DELIVERY_OUTCOMES: tuple[str, ...] = (DELIVERY_PENDING, DELIVERY_DELIVERED, DELIVERY_FAILED, DELIVERY_CREDITED)
# Why a delivery failed. Only `upstream_5xx` and `connect_error` are credited by default; `timeout` unless the
# merchant excluded timeouts; `oversized` (the upstream answered, the gateway refused to relay it) never.
FAILURE_UPSTREAM_5XX = "upstream_5xx"
FAILURE_CONNECT_ERROR = "connect_error"
FAILURE_TIMEOUT = "timeout"
FAILURE_OVERSIZED = "oversized"
DELIVERY_FAILURES: tuple[str, ...] = (FAILURE_UPSTREAM_5XX, FAILURE_CONNECT_ERROR, FAILURE_TIMEOUT, FAILURE_OVERSIZED)
# The merchant's failed-delivery credit policy, stamped on the settlement when it settles (NULL = not covered).
CREDIT_POLICY_ERRORS = "errors"
CREDIT_POLICY_ERRORS_AND_TIMEOUTS = "errors_and_timeouts"
CREDIT_POLICIES: tuple[str, ...] = (CREDIT_POLICY_ERRORS, CREDIT_POLICY_ERRORS_AND_TIMEOUTS)
DELIVERY_FAILURE_IFF_FAILED_SQL = "(delivery_failure IS NOT NULL) = (delivery_outcome IN ('failed', 'credited'))"
UNDELIVERED_SETTLEMENT_SQL = (
    "status = 'settled' AND delivery_outcome = 'failed' AND failed_delivery_credit_policy IS NOT NULL"
)
STALE_PENDING_SETTLEMENT_SQL = "status = 'settled' AND delivery_outcome = 'pending' AND pending_alerted_at IS NULL"
EXACT_V2_SHAPE_SQL = (
    "payment_scheme <> 'kaspa-exact-v2' OR (fee_amount_sompi = 0 AND treasury_address IS NULL "
    "AND payment_nonce IS NULL AND k402_payment_id IS NULL AND payer_address IS NOT NULL)"
)


# CONTRACT v2.12 free trial limits (also enforced by Pydantic and by DB CHECKs).
TRIAL_MAX_CALLS = 100
TRIAL_DAILY_CAP_DEFAULT = 100
TRIAL_DAILY_CAP_MAX = 100_000

# CONTRACT v2.13 prepaid credit expiry: days after the latest deposit (None = credit never expires).
PREPAID_EXPIRY_DAYS_MAX = 3650


class SettlementStatus(enum.StrEnum):
    PENDING = "pending"
    SETTLED = "settled"
    REJECTED = "rejected"


class PriceCurrency(enum.StrEnum):
    KAS = "KAS"
    USD = "USD"


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Merchant(TimestampMixin, Base):
    __tablename__ = "merchants"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kaspa_address: Mapped[str | None] = mapped_column(String(100), nullable=True)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    contact_handle: Mapped[str | None] = mapped_column(String(64), nullable=True)
    api_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    # Internal or test merchant. Excluded from public merchant counts and stats; otherwise behaves as any merchant.
    is_internal: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # CONTRACT v2.13: default prepaid credit expiry for this merchant's buyers (None = never expires).
    prepaid_expiry_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Failed-delivery auto-credit policy (opt-out, CONTRACT v2.14). On while `failed_delivery_credit_disabled_at` is
    # NULL or older than `failed_delivery_credit_enabled_at` (the times of the last switch). The policy in force is
    # stamped on each settlement when it settles (`settlements.failed_delivery_credit_policy`), so a later switch
    # never adds or drops credit for calls already paid.
    failed_delivery_credit_enabled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    failed_delivery_credit_disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # False = upstream timeouts are not credited (5xx answers and connection errors still are).
    failed_delivery_credit_timeouts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    # Default basis for a refund created without an explicit amount: "usd_value" keeps the original USD value,
    # "kas_amount" keeps the original KAS amount.
    refund_basis_default: Mapped[str] = mapped_column(
        String(16), nullable=False, default="kas_amount", server_default="kas_amount"
    )
    # Currency the merchant files its books in. Checkout prices may use any supported currency.
    filing_currency: Mapped[str] = mapped_column(String(3), nullable=False, default="USD", server_default="USD")

    endpoints: Mapped[list["Endpoint"]] = relationship(back_populates="merchant", cascade="all, delete-orphan")
    settlements: Mapped[list["Settlement"]] = relationship(back_populates="merchant")

    __table_args__ = (
        Index("ix_merchants_kaspa_address", "kaspa_address", unique=True),
        Index("ix_merchants_email", "email", unique=True, postgresql_where="email IS NOT NULL"),
        Index("ix_merchants_api_key_hash", "api_key_hash", unique=True),
        CheckConstraint(
            f"prepaid_expiry_days BETWEEN 1 AND {PREPAID_EXPIRY_DAYS_MAX}", name="prepaid_expiry_days_range"
        ),
        CheckConstraint("refund_basis_default IN ('usd_value', 'kas_amount')", name="refund_basis_default_known"),
        CheckConstraint(
            "filing_currency IN ("
            "'USD', 'EUR', 'GBP', 'CAD', 'AUD', 'JPY', 'CHF', 'NZD', 'SGD', 'HKD', 'SEK', 'NOK', 'DKK', 'RON')",
            name="filing_currency_known",
        ),
    )


class Endpoint(TimestampMixin, Base):
    __tablename__ = "endpoints"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    category: Mapped[str | None] = mapped_column(String(60), nullable=True)
    listing_type: Mapped[str] = mapped_column(String(10), nullable=False, default="api", server_default="api")
    agent_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    # CONTRACT v2.14: capability tags from AGENT_ROLES that tell AI agent buyers what the endpoint is for.
    agent_roles: Mapped[list[str]] = mapped_column(ARRAY(String(20)), nullable=False, default=list, server_default="{}")
    # CONTRACT v2.15: metered endpoints bill actual usage from the prepaid balance. `price_sompi` is then the
    # maximum charge per call (price_per_unit_sompi * max_units_per_call).
    pricing_mode: Mapped[str] = mapped_column(String(10), nullable=False, default="flat", server_default="flat")
    unit: Mapped[str | None] = mapped_column(String(20), nullable=True)
    price_per_unit_sompi: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    max_units_per_call: Mapped[int | None] = mapped_column(Integer, nullable=True)
    upstream_url: Mapped[str] = mapped_column(Text, nullable=False)
    upstream_headers_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    price_currency: Mapped[PriceCurrency] = mapped_column(
        Enum(
            PriceCurrency,
            name="price_currency",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=PriceCurrency.KAS,
        server_default=PriceCurrency.KAS.value,
    )
    price_sompi: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    price_usd_micros: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    allowed_methods: Mapped[list[str]] = mapped_column(
        ARRAY(String(10)), nullable=False, default=lambda: ["GET"], server_default="{GET}"
    )
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    is_public_listed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # CONTRACT v2.11: paid only from a prepaid balance. Such an endpoint may be priced below the on-chain minimum
    # (0.6 KAS) and its 402 offers no on-chain terms. Every endpoint also accepts prepaid debits.
    prepaid_only: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # kasgate-channels-v1: explicit opt-in; a voucher is accepted only when this and CHANNELS_ENABLED are both true.
    channels_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # KasRelay P3 c2: optional lower voucher increment for channel payers; null = use price_sompi.
    channel_price_sompi: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # CONTRACT v2.12: unpaid calls each buyer key gets (0 = no trial) and the endpoint's total trial calls per UTC day.
    free_trial_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    trial_daily_cap: Mapped[int] = mapped_column(
        Integer, nullable=False, default=TRIAL_DAILY_CAP_DEFAULT, server_default=str(TRIAL_DAILY_CAP_DEFAULT)
    )
    # CONTRACT v2.13: prepaid credit expiry for deposits made through this endpoint; None = the merchant default.
    prepaid_expiry_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Pricing abuse resistance (0034): public price-change transparency, spike warning, circuit breaker, reputation.
    price_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    previous_price_sompi: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    price_spike_warning: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    circuit_broken_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reputation_score: Mapped[int] = mapped_column(Integer, nullable=False, default=100, server_default="100")
    # kasgate-private-402-v1 (Phase 4A, 0018): the seller's X25519 public key (64 lowercase hex) and account-level
    # watch-only kpub/ktub. `private_hd_next_index` is the next unused derivation index (PR 3 allocates it; 2^31 means
    # exhausted). No index: no query filters on these columns.
    private_402_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    private_pubkey: Mapped[str | None] = mapped_column(Text, nullable=True)
    private_hd_xpub: Mapped[str | None] = mapped_column(Text, nullable=True)
    private_hd_next_index: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")

    merchant: Mapped[Merchant] = relationship(back_populates="endpoints")
    settlements: Mapped[list["Settlement"]] = relationship(back_populates="endpoint")

    @property
    def agent(self) -> dict[str, Any] | None:
        from app.agent_listings import agent_data

        return agent_data(self)

    @property
    def visibility(self) -> str | None:
        from app.agent_listings import visibility_data

        return visibility_data(self)

    __table_args__ = (
        Index("ix_endpoints_slug", "slug", unique=True),
        Index("ix_endpoints_merchant_id", "merchant_id"),
        Index("ix_endpoints_directory", "is_public_listed", "is_active"),
        Index("ix_endpoints_category", "category"),
        Index("ix_endpoints_pricing_mode", "pricing_mode"),
        CheckConstraint(
            "(pricing_mode = 'flat' AND unit IS NULL AND price_per_unit_sompi IS NULL "
            "AND max_units_per_call IS NULL) OR "
            "(pricing_mode = 'metered' AND unit IN ('request_kb', 'response_kb', 'second') "
            "AND price_per_unit_sompi > 0 AND max_units_per_call BETWEEN 1 AND 1000000 "
            "AND prepaid_only AND price_currency = 'KAS')",
            name="pricing_mode_consistent",
        ),
        Index("ix_endpoints_agent_roles", "agent_roles", postgresql_using="gin"),
        CheckConstraint(
            "agent_roles <@ ARRAY['research', 'finance', 'coding', 'media', 'scraping', 'data', 'agent-worker', "
            "'kaspa-node']"
            "::varchar[]",
            name="agent_roles_known",
        ),
        CheckConstraint(
            "(price_currency = 'KAS' AND price_sompi > 0 AND price_usd_micros IS NULL) OR "
            "(price_currency = 'USD' AND price_usd_micros > 0 AND price_sompi IS NULL)",
            name="price_matches_currency",
        ),
        CheckConstraint("cardinality(allowed_methods) > 0", name="methods_not_empty"),
        CheckConstraint(
            "(listing_type = 'api' AND agent_details IS NULL) OR "
            "(listing_type = 'agent' AND agent_details IS NOT NULL)",
            name="listing_type_consistent",
        ),
        CheckConstraint(f"free_trial_calls BETWEEN 0 AND {TRIAL_MAX_CALLS}", name="free_trial_calls_range"),
        CheckConstraint(f"trial_daily_cap BETWEEN 1 AND {TRIAL_DAILY_CAP_MAX}", name="trial_daily_cap_range"),
        CheckConstraint(
            f"prepaid_expiry_days BETWEEN 1 AND {PREPAID_EXPIRY_DAYS_MAX}", name="prepaid_expiry_days_range"
        ),
        CheckConstraint(
            "channel_price_sompi IS NULL OR channel_price_sompi >= 1",
            name="channel_price_sompi",
        ),
        CheckConstraint(
            "NOT private_402_enabled OR (private_pubkey IS NOT NULL AND private_hd_xpub IS NOT NULL)",
            name="private_402_keys",
        ),
        CheckConstraint("private_pubkey IS NULL OR private_pubkey ~ '^[0-9a-f]{64}$'", name="private_pubkey_hex"),
        CheckConstraint(
            f"private_hd_next_index BETWEEN 0 AND {PRIVATE_HD_INDEX_MAX + 1}", name="private_hd_next_index"
        ),
        CheckConstraint("reputation_score >= 0 AND reputation_score <= 100", name="reputation_score_range"),
    )


class Settlement(Base):
    __tablename__ = "settlements"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tx_id: Mapped[str] = mapped_column(String(64), nullable=False)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    network: Mapped[str] = mapped_column(String(20), nullable=False)
    # "kaspa-exact-v1" (PAYMENT-SIGNATURE, KasGate terms), "k402-kaspa-utxo" (X-K402-Payment) - both carry the
    # treasury output - or "kaspa-exact-v2" (PAYMENT-SIGNATURE, community kaspa-x402 x402 scheme `exact` with
    # extra.binding `kaspa-exact-v2`, CONTRACT v2.10): no treasury output, no platform fee during the beta.
    payment_scheme: Mapped[str] = mapped_column(
        String(20), nullable=False, default="kaspa-exact-v1", server_default="kaspa-exact-v1"
    )
    # NULL only for k402: an unmodified k402 client proves no payer address (no payerProof).
    payer_address: Mapped[str | None] = mapped_column(String(100), nullable=True)
    merchant_address: Mapped[str] = mapped_column(String(100), nullable=False)
    treasury_address: Mapped[str | None] = mapped_column(String(100), nullable=True)
    amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    merchant_amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kas_usd_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    usd_value_at_settlement: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    status: Mapped[SettlementStatus] = mapped_column(
        Enum(
            SettlementStatus,
            name="settlement_status",
            values_callable=lambda e: [m.value for m in e],
        ),
        nullable=False,
        default=SettlementStatus.PENDING,
        server_default=SettlementStatus.PENDING.value,
    )
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_method: Mapped[str] = mapped_column(String(10), nullable=False)
    request_path: Mapped[str] = mapped_column(Text, nullable=False)
    upstream_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    payment_nonce: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # kaspa-exact-v2 only: the x402 payment-identifier and the gateway's request fingerprint (requestHash).
    payment_identifier: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    k402_payment_id: Mapped[str | None] = mapped_column(String(18), nullable=True)
    # kasgate-private-402-v1 (0019): the per-session HD index whose derived address this payment paid (output 0).
    private_hd_index: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    delivery_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    # CONTRACT v2.14: outcome of the last delivery (see DELIVERY_OUTCOMES), why it failed, the merchant's
    # failed-delivery credit policy at settle time (NULL = this payment is never credited), and when a still-
    # `pending` row was first alerted after the redelivery window plus grace.
    delivery_outcome: Mapped[str | None] = mapped_column(String(10), nullable=True)
    delivery_failure: Mapped[str | None] = mapped_column(String(16), nullable=True)
    failed_delivery_credit_policy: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Set once when the ledger sweep finds this row still `pending` after the redelivery window plus grace
    # (a crash or a failed outcome write). The settlement is not credited; operators alert on the ERROR log.
    pending_alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    endpoint: Mapped[Endpoint] = relationship(back_populates="settlements")
    merchant: Mapped[Merchant] = relationship(back_populates="settlements")

    __table_args__ = (
        Index("ix_settlements_tx_id", "tx_id", unique=True),
        Index("ix_settlements_payment_nonce", "payment_nonce", unique=True),
        Index("ix_settlements_merchant_created", "merchant_id", "created_at"),
        Index("ix_settlements_endpoint_created", "endpoint_id", "created_at"),
        Index("ix_settlements_payer_address", "payer_address"),
        Index("ix_settlements_k402_payment_id", "k402_payment_id", unique=True),
        Index("ix_settlements_payment_identifier", "payment_identifier", unique=True),
        # Failed-delivery auto-credit sweeper: covered settlements whose last delivery failed.
        Index("ix_settlements_undelivered", "settled_at", postgresql_where=UNDELIVERED_SETTLEMENT_SQL),
        # Sweep of settlements still `pending` after the redelivery window plus grace (crash / lost outcome write).
        Index("ix_settlements_stale_pending", "settled_at", postgresql_where=STALE_PENDING_SETTLEMENT_SQL),
        # Operator statement window (P3 0016): COALESCE(settled_at, created_at) for settled rows.
        Index(
            "ix_settlements_merchant_occurred",
            "merchant_id",
            text("(COALESCE(settled_at, created_at))"),
            postgresql_where="status = 'settled'",
        ),
        CheckConstraint("amount_sompi > 0", name="amount_positive"),
        CheckConstraint("merchant_amount_sompi > 0 AND fee_amount_sompi >= 0", name="outputs_positive"),
        CheckConstraint("merchant_amount_sompi + fee_amount_sompi = amount_sompi", name="split_sums_to_total"),
        CheckConstraint("tx_id ~ '^[0-9a-f]{64}$'", name="tx_id_hex64"),
        CheckConstraint("payment_nonce ~ '^[0-9a-f]{32}$'", name="payment_nonce_hex32"),
        CheckConstraint("delivery_attempts >= 1", name="delivery_attempts_positive"),
        CheckConstraint(PAYMENT_SCHEME_KNOWN_SQL, name="payment_scheme_known"),
        CheckConstraint(EXACT_V2_IDENTIFIERS_SQL, name="exact_v2_identifiers"),
        CheckConstraint(TREASURY_SPLIT_SQL, name="treasury_split_unless_exact_v2"),
        CheckConstraint(EXACT_V2_SHAPE_SQL, name="exact_v2_shape"),
        CheckConstraint("payment_identifier ~ '^[A-Za-z0-9_-]{16,128}$'", name="payment_identifier_format"),
        CheckConstraint("request_hash ~ '^[0-9a-f]{64}$'", name="request_hash_hex64"),
        CheckConstraint(
            "(payment_scheme = 'k402-kaspa-utxo') = (k402_payment_id IS NOT NULL)", name="k402_payment_id_iff_k402"
        ),
        CheckConstraint("k402_payment_id ~ '^p_[0-9a-f]{16}$'", name="k402_payment_id_format"),
        CheckConstraint(
            "payment_scheme = 'k402-kaspa-utxo' OR payer_address IS NOT NULL", name="payer_required_for_v1"
        ),
        CheckConstraint(f"delivery_outcome IN ({_sql_list(DELIVERY_OUTCOMES)})", name="delivery_outcome_known"),
        CheckConstraint(f"delivery_failure IN ({_sql_list(DELIVERY_FAILURES)})", name="delivery_failure_known"),
        CheckConstraint(DELIVERY_FAILURE_IFF_FAILED_SQL, name="delivery_failure_iff_failed"),
        CheckConstraint(f"failed_delivery_credit_policy IN ({_sql_list(CREDIT_POLICIES)})", name="credit_policy_known"),
        CheckConstraint(
            f"private_hd_index IS NULL OR private_hd_index BETWEEN 0 AND {PRIVATE_HD_INDEX_MAX}",
            name="private_hd_index",
        ),
    )


# ---------------------------------------------------------------- prepaid credit (CONTRACT v2.11)

PREPAID_DEBIT_DEBITED = "debited"
PREPAID_DEBIT_REFUNDED = "refunded"
BALANCE_IDENTITY_SQL = (
    "balance_sompi = deposited_sompi + credited_sompi - debited_sompi - refunded_sompi - expired_sompi"
)
# CONTRACT v2.14: `credit_balance_sompi` is the part of the balance that came from failed-delivery credits and is
# still unspent. Calls spend it first; it is never refundable on-chain; expiry clears it. It never exceeds the
# credit ever granted nor what is spendable (balance minus the refund hold), so refundable = spendable - it.
CREDIT_BALANCE_SQL = "credit_balance_sompi BETWEEN 0 AND LEAST(credited_sompi, balance_sompi - refund_hold_sompi)"
FAILED_DELIVERY_CREDIT_ROW_SQL = "kind = 'failed_delivery_credit'"
# v2.13 (0008) allows a 0-sompi `refund` row (a late payout that found nothing left to debit); v2.14 adds a 0-sompi
# failed-delivery credit row fully clamped by the balance cap (its shortfall > 0).
LEDGER_AMOUNT_SQL = (
    "amount_sompi > 0 OR (kind = 'refund' AND amount_sompi = 0) "
    "OR (kind = 'failed_delivery_credit' AND amount_sompi = 0 AND shortfall_sompi > 0)"
)
LEDGER_SHORTFALL_SQL = "shortfall_sompi >= 0 AND (shortfall_sompi = 0 OR kind = 'failed_delivery_credit')"
# Credit rows, and only they, carry settlement_id + slug + credit_reason; they also carry tx_id and are credits.
CREDIT_ROWS_CARRY_SETTLEMENT_SQL = (
    "(kind = 'failed_delivery_credit') = (settlement_id IS NOT NULL) "
    "AND (settlement_id IS NOT NULL) = (slug IS NOT NULL) "
    "AND (slug IS NOT NULL) = (credit_reason IS NOT NULL) "
    "AND (kind <> 'failed_delivery_credit' OR (tx_id IS NOT NULL AND direction = 'credit'))"
)


class PrepaidBalance(TimestampMixin, Base):
    """One running prepaid credit balance per (buyer P2PK key, merchant).

    KasGate holds no funds: every deposit already paid the merchant (output 0) and the treasury (output 1) on-chain.
    The balance is an off-chain record of calls the merchant has been prepaid for. `balance_sompi` can never go
    negative and always equals `deposited_sompi + credited_sompi - debited_sompi - refunded_sompi - expired_sompi`
    (refunded debits are subtracted from `debited_sompi`; `credited_sompi` is the merchant share of failed on-chain
    deliveries credited back, see `prepaid_ledger_entries` kind `failed_delivery_credit`).
    CONTRACT v2.13: `refund_hold_sompi` is the part of the balance an open refund request has set aside (it cannot
    be spent); it leaves the balance as `refunded_sompi` only once the merchant's payout transaction is seen on-chain.
    Spendable credit is `balance_sompi - refund_hold_sompi`, and none while `expires_at` has passed.
    CONTRACT v2.14: `credit_balance_sompi` is the unspent failed-delivery credit inside the balance. Debits spend it
    before deposited funds, refunds can never take it (refundable = spendable - credit_balance) and expiry clears it.
    """

    __tablename__ = "prepaid_balances"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    # x-only Schnorr key of the P2PK address that made the deposits; the only key that can authorise debits.
    payer_public_key: Mapped[str] = mapped_column(String(64), nullable=False)
    balance_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    deposited_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    debited_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    refunded_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    expired_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    refund_hold_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    credited_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    credit_balance_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_prepaid_balances_merchant_id_payer_public_key", "merchant_id", "payer_public_key", unique=True),
        Index("ix_prepaid_balances_payer_address", "payer_address"),
        Index("ix_prepaid_balances_expires_at", "expires_at", postgresql_where="expires_at IS NOT NULL"),
        CheckConstraint("balance_sompi >= 0", name="balance_not_negative"),
        CheckConstraint(
            "deposited_sompi >= 0 AND debited_sompi >= 0 AND refunded_sompi >= 0 AND expired_sompi >= 0",
            name="totals_not_negative",
        ),
        CheckConstraint(BALANCE_IDENTITY_SQL, name="balance_matches_totals"),
        CheckConstraint("credited_sompi >= 0", name="credited_not_negative"),
        CheckConstraint(CREDIT_BALANCE_SQL, name="credit_balance_within_spendable"),
        CheckConstraint("refund_hold_sompi BETWEEN 0 AND balance_sompi", name="refund_hold_within_balance"),
        CheckConstraint("payer_public_key ~ '^[0-9a-f]{64}$'", name="payer_public_key_hex64"),
    )


class PrepaidDeposit(Base):
    """A prepaid deposit: the on-chain kaspa-exact-v1 split payment (its `settlements` row) that funded a balance."""

    __tablename__ = "prepaid_deposits"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    balance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prepaid_balances.id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    settlement_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("settlements.id", ondelete="RESTRICT"), nullable=False
    )
    tx_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    deposit_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    credit_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_prepaid_deposits_tx_id", "tx_id", unique=True),
        Index("ix_prepaid_deposits_settlement_id", "settlement_id", unique=True),
        Index("ix_prepaid_deposits_balance_id", "balance_id"),
        Index("ix_prepaid_deposits_merchant_created", "merchant_id", "created_at"),
        CheckConstraint("tx_id ~ '^[0-9a-f]{64}$'", name="tx_id_hex64"),
        CheckConstraint("credit_sompi > 0 AND fee_sompi > 0", name="amounts_positive"),
        CheckConstraint("credit_sompi + fee_sompi = deposit_sompi", name="split_sums_to_deposit"),
    )


class PrepaidDebit(Base):
    """One off-chain prepaid call: a signed, single-use debit of a balance. Not revenue: the deposit was."""

    __tablename__ = "prepaid_debits"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    balance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prepaid_balances.id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="RESTRICT"), nullable=False
    )
    nonce: Mapped[str] = mapped_column(String(32), nullable=False)
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kas_usd_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    usd_value: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=PREPAID_DEBIT_DEBITED, server_default=PREPAID_DEBIT_DEBITED
    )
    request_method: Mapped[str] = mapped_column(String(10), nullable=False)
    request_path: Mapped[str] = mapped_column(Text, nullable=False)
    body_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    upstream_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # CONTRACT v2.14: the part of `amount_sompi` paid from failed-delivery credit (spent first); a refunded debit
    # gives exactly this part back to `credit_balance_sompi`, so a failed call never turns credit into deposit.
    credit_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_prepaid_debits_nonce", "nonce", unique=True),
        Index("ix_prepaid_debits_balance_id", "balance_id"),
        Index("ix_prepaid_debits_merchant_created", "merchant_id", "created_at"),
        Index("ix_prepaid_debits_endpoint_created", "endpoint_id", "created_at"),
        CheckConstraint("amount_sompi > 0", name="amount_positive"),
        CheckConstraint("nonce ~ '^[0-9a-f]{32}$'", name="nonce_hex32"),
        CheckConstraint("body_hash ~ '^[0-9a-f]{64}$'", name="body_hash_hex64"),
        CheckConstraint("status IN ('debited', 'refunded')", name="status_known"),
        CheckConstraint("(status = 'refunded') = (refunded_at IS NOT NULL)", name="refunded_at_iff_refunded"),
        CheckConstraint("credit_sompi BETWEEN 0 AND amount_sompi", name="credit_within_amount"),
    )


# ---------------------------------------------------------------- prepaid refunds and expiry (CONTRACT v2.13)

PREPAID_REFUND_REQUESTED = "requested"
PREPAID_REFUND_PAYING = "paying"
PREPAID_REFUND_PAYOUT_SUBMITTED = "payout_submitted"
PREPAID_REFUND_PAID = "paid"
PREPAID_REFUND_REJECTED = "rejected"
PREPAID_REFUND_CANCELLED = "cancelled"
PREPAID_REFUND_OPEN_STATUSES: tuple[str, ...] = (
    PREPAID_REFUND_REQUESTED,
    PREPAID_REFUND_PAYING,
    PREPAID_REFUND_PAYOUT_SUBMITTED,
)
PREPAID_REFUND_STATUSES: tuple[str, ...] = (
    *PREPAID_REFUND_OPEN_STATUSES,
    PREPAID_REFUND_PAID,
    PREPAID_REFUND_REJECTED,
    PREPAID_REFUND_CANCELLED,
)
LEDGER_KIND_REFUND = "refund"
LEDGER_KIND_EXPIRY = "expiry"
LEDGER_KIND_FAILED_DELIVERY_CREDIT = "failed_delivery_credit"
LEDGER_KIND_L1_WEBHOOK_DEBIT = "l1_webhook_debit"
LEDGER_KIND_AGENT_BUDGET_DEBIT = "agent_budget_debit"
LEDGER_KIND_AGENT_BUDGET_REFUND = "agent_budget_refund"
LEDGER_KINDS: tuple[str, ...] = (
    LEDGER_KIND_REFUND,
    LEDGER_KIND_EXPIRY,
    LEDGER_KIND_FAILED_DELIVERY_CREDIT,
    LEDGER_KIND_L1_WEBHOOK_DEBIT,
    LEDGER_KIND_AGENT_BUDGET_DEBIT,
    LEDGER_KIND_AGENT_BUDGET_REFUND,
)
CREDIT_REASON_ATTEMPTS_EXHAUSTED = "attempts_exhausted"
CREDIT_REASON_WINDOW_EXPIRED = "window_expired"
CREDIT_REASONS: tuple[str, ...] = (CREDIT_REASON_ATTEMPTS_EXHAUSTED, CREDIT_REASON_WINDOW_EXPIRED)
PAYOUT_ATTEMPT_PENDING = "pending"
PAYOUT_ATTEMPT_CONFIRMED = "confirmed"
PAYOUT_ATTEMPT_INVALID = "invalid"
PAYOUT_ATTEMPT_DUPLICATE = "duplicate"
PAYOUT_ATTEMPT_ABANDONED = "abandoned"
PAYOUT_ATTEMPT_STATUSES: tuple[str, ...] = (
    PAYOUT_ATTEMPT_PENDING,
    PAYOUT_ATTEMPT_CONFIRMED,
    PAYOUT_ATTEMPT_INVALID,
    PAYOUT_ATTEMPT_DUPLICATE,
    PAYOUT_ATTEMPT_ABANDONED,
)
# `scan`: found by the gateway itself on the node (mempool or UTXO index) when the buyer tried to cancel.
PAYOUT_METHODS: tuple[str, ...] = ("tx_id", "transaction", "scan")


class PrepaidRefund(TimestampMixin, Base):
    """A buyer's signed request to get unused prepaid credit back, and the merchant's on-chain payout of it.

    KasGate never moves the coins: the merchant pays `amount_sompi` from their own wallet to `payer_address` (an
    ordinary payment with no platform fee and no treasury output). Opening a request moves the amount into the
    balance's `refund_hold_sompi`; the ledger is debited only when the payout `tx_id` is seen on-chain (status
    `paid`). A rejected or cancelled request releases the hold. At most one request per balance is open at a time.

    `paying` is the merchant's claim (before broadcasting): the buyer cannot cancel it. Every attempted payout
    transaction is kept in `prepaid_refund_payouts`; `tx_id` here is the latest attempt while `payout_submitted` and
    the confirmed payout once `paid`. A payout confirmed for a refund that was already cancelled or rejected is still
    recorded (`late_paid_from`), debiting what the balance still holds (`shortfall_sompi` is what it could not).
    """

    __tablename__ = "prepaid_refunds"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    balance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prepaid_balances.id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    payer_public_key: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PREPAID_REFUND_REQUESTED, server_default=PREPAID_REFUND_REQUESTED
    )
    # The single-use nonce of the signed buyer request that opened this refund.
    request_nonce: Mapped[str] = mapped_column(String(32), nullable=False)
    # The merchant's payout transaction (latest attempt while payout_submitted, the confirmed one once paid).
    tx_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The first claim: claims cannot be renewed past first_claimed_at + prepaid_refund_claim_max_seconds. Kept after
    # the claim ends, so a cancel knows the merchant may have broadcast a payout.
    first_claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Virtual DAA at the first claim: the pre-cancel UTXO scan ignores outputs with blockDaaScore <= this (older
    # than the claim). Null only when the node could not be asked at claim time (the scan then does not filter).
    first_claimed_daa_score: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # A cancelled refund the merchant had claimed keeps its amount in the balance's refund hold until this time.
    hold_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a payout was confirmed after the refund had been cancelled or rejected.
    late_paid_from: Mapped[str | None] = mapped_column(String(16), nullable=True)
    shortfall_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    payout_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_prepaid_refunds_tx_id", "tx_id", unique=True),
        Index("ix_prepaid_refunds_request_nonce", "request_nonce", unique=True),
        Index("ix_prepaid_refunds_merchant_status_created", "merchant_id", "status", "created_at"),
        Index("ix_prepaid_refunds_hold_until", "hold_until", postgresql_where="hold_until IS NOT NULL"),
        Index(
            "ix_prepaid_refunds_open_balance_id",
            "balance_id",
            unique=True,
            postgresql_where=f"status IN ({_sql_list(PREPAID_REFUND_OPEN_STATUSES)})",
        ),
        CheckConstraint("amount_sompi > 0", name="amount_positive"),
        CheckConstraint("shortfall_sompi BETWEEN 0 AND amount_sompi", name="shortfall_within_amount"),
        CheckConstraint(
            "late_paid_from IS NULL OR (late_paid_from IN ('cancelled', 'rejected') AND status = 'paid')",
            name="late_paid_from_known",
        ),
        CheckConstraint("late_paid_from IS NOT NULL OR shortfall_sompi = 0", name="shortfall_only_when_late"),
        CheckConstraint("status <> 'paying' OR claimed_at IS NOT NULL", name="paying_is_claimed"),
        CheckConstraint(
            "claimed_at IS NULL OR first_claimed_at IS NOT NULL",
            name="claimed_has_first_claim",
        ),
        CheckConstraint("hold_until IS NULL OR status = 'cancelled'", name="hold_until_only_cancelled"),
        CheckConstraint(
            "first_claimed_daa_score IS NULL OR (first_claimed_at IS NOT NULL AND first_claimed_daa_score >= 0)",
            name="claimed_daa_after_first_claim",
        ),
        CheckConstraint(f"status IN ({_sql_list(PREPAID_REFUND_STATUSES)})", name="status_known"),
        CheckConstraint("tx_id ~ '^[0-9a-f]{64}$'", name="tx_id_hex64"),
        CheckConstraint("request_nonce ~ '^[0-9a-f]{32}$'", name="request_nonce_hex32"),
        CheckConstraint("payer_public_key ~ '^[0-9a-f]{64}$'", name="payer_public_key_hex64"),
        CheckConstraint("(status IN ('payout_submitted', 'paid')) = (tx_id IS NOT NULL)", name="tx_id_iff_payout"),
        CheckConstraint(
            "(status = 'payout_submitted') = (payout_submitted_at IS NOT NULL)",
            name="payout_submitted_at_iff_submitted",
        ),
        CheckConstraint("(status = 'paid') = (paid_at IS NOT NULL)", name="paid_at_iff_paid"),
        CheckConstraint(
            "(status IN ('paid', 'rejected', 'cancelled')) = (resolved_at IS NOT NULL)", name="resolved_at_iff_closed"
        ),
    )


class PrepaidLedgerEntry(Base):
    """One movement of a prepaid balance that is neither a deposit nor a call debit: a paid refund, an expiry, or a
    failed-delivery credit.

    `amount_sompi` is positive, except for a late payout (of an already cancelled or rejected refund) that found
    nothing left to debit, recorded with 0; `direction` says which way it moved the balance. Refund rows carry the
    merchant's payout `tx_id` and `refund_id`. `failed_delivery_credit` rows (direction `credit`) carry the paid
    call's on-chain `tx_id`, its `settlement_id`, the endpoint `slug` and the `credit_reason`; their amount is the
    merchant share of that payment (the treasury fee in output 1 is never reversed). At most one credit row exists
    per tx_id and per settlement (unique partial indexes), which makes crediting idempotent.
    """

    __tablename__ = "prepaid_ledger_entries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    balance_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prepaid_balances.id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    direction: Mapped[str] = mapped_column(String(6), nullable=False)
    amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tx_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    refund_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prepaid_refunds.id", ondelete="RESTRICT"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    settlement_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("settlements.id", ondelete="RESTRICT"), nullable=True
    )
    slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    credit_reason: Mapped[str | None] = mapped_column(String(20), nullable=True)
    # Credit rows: the part of the merchant share NOT credited because the balance reached PREPAID_MAX_BALANCE_SOMPI.
    shortfall_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_prepaid_ledger_entries_tx_id", "tx_id"),
        Index(
            "ix_prepaid_ledger_entries_credit_tx_id",
            "tx_id",
            unique=True,
            postgresql_where=FAILED_DELIVERY_CREDIT_ROW_SQL,
        ),
        Index("ix_prepaid_ledger_entries_settlement_id", "settlement_id", unique=True),
        Index("ix_prepaid_ledger_entries_slug", "slug"),
        Index("ix_prepaid_ledger_entries_balance_id", "balance_id"),
        Index(
            "ix_prepaid_ledger_entries_credit_balance_created",
            "balance_id",
            desc("created_at"),
            desc("id"),
            postgresql_where=FAILED_DELIVERY_CREDIT_ROW_SQL,
        ),
        Index("ix_prepaid_ledger_entries_merchant_created", "merchant_id", "created_at"),
        Index("ix_prepaid_ledger_entries_refund_id", "refund_id", unique=True),
        CheckConstraint(LEDGER_AMOUNT_SQL, name="amount_valid"),
        CheckConstraint(LEDGER_SHORTFALL_SQL, name="shortfall_only_on_credit_rows"),
        CheckConstraint("balance_after_sompi >= 0", name="balance_after_not_negative"),
        CheckConstraint(f"kind IN ({_sql_list(LEDGER_KINDS)})", name="kind_known"),
        CheckConstraint("direction IN ('credit', 'debit')", name="direction_known"),
        CheckConstraint("tx_id ~ '^[0-9a-f]{64}$'", name="tx_id_hex64"),
        CheckConstraint(
            "(kind = 'refund') = (refund_id IS NOT NULL AND tx_id IS NOT NULL)", name="refund_rows_carry_payout"
        ),
        CheckConstraint(
            CREDIT_ROWS_CARRY_SETTLEMENT_SQL,
            name="credit_rows_carry_settlement",
        ),
        CheckConstraint(f"credit_reason IN ({_sql_list(CREDIT_REASONS)})", name="credit_reason_known"),
    )


class PrepaidRefundPayout(TimestampMixin, Base):
    """Every payout transaction a merchant posted (or the gateway broadcast) for a refund, kept for good.

    A tx_id can belong to one refund only (unique index). `pending` attempts are re-checked by the ledger worker,
    even after the refund went back to `requested`, until confirmed, proven invalid, or `abandoned` after
    `prepaid_payout_attempt_max_seconds`. `payload_verified` records that the `kasgate:v1:refund:<id>` payload was
    seen (mempool entry or the signed transaction itself), which a later UTXO-index sighting relies on.
    """

    __tablename__ = "prepaid_refund_payouts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    refund_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("prepaid_refunds.id", ondelete="RESTRICT"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="RESTRICT"), nullable=False
    )
    tx_id: Mapped[str] = mapped_column(String(64), nullable=False)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PAYOUT_ATTEMPT_PENDING, server_default=PAYOUT_ATTEMPT_PENDING
    )
    payload_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    check_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_prepaid_refund_payouts_tx_id", "tx_id", unique=True),
        Index("ix_prepaid_refund_payouts_refund_id", "refund_id"),
        Index(
            "ix_prepaid_refund_payouts_pending_next_check",
            "next_check_at",
            postgresql_where=f"status = '{PAYOUT_ATTEMPT_PENDING}'",
        ),
        CheckConstraint("tx_id ~ '^[0-9a-f]{64}$'", name="tx_id_hex64"),
        CheckConstraint(f"status IN ({_sql_list(PAYOUT_ATTEMPT_STATUSES)})", name="status_known"),
        CheckConstraint(f"method IN ({_sql_list(PAYOUT_METHODS)})", name="method_known"),
        CheckConstraint("check_count >= 0 AND error_count >= 0", name="counts_not_negative"),
        CheckConstraint("(status = 'pending') = (resolved_at IS NULL)", name="resolved_at_iff_resolved"),
        CheckConstraint(
            "(status IN ('confirmed', 'duplicate')) = (confirmed_at IS NOT NULL)", name="confirmed_at_iff_confirmed"
        ),
    )


# ---------------------------------------------------------------- free trial calls (CONTRACT v2.12)

TRIAL_CALL_USED = "used"
TRIAL_CALL_REFUNDED = "refunded"


class TrialUsage(TimestampMixin, Base):
    """How many free trial calls one buyer key has used on one endpoint. `calls_used` never exceeds the endpoint's
    `free_trial_calls` at the moment of each call (conditional UPDATE under the row lock)."""

    __tablename__ = "trial_usages"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    payer_public_key: Mapped[str] = mapped_column(String(64), nullable=False)
    calls_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        Index("ix_trial_usages_endpoint_id_payer_public_key", "endpoint_id", "payer_public_key", unique=True),
        Index("ix_trial_usages_merchant_id", "merchant_id"),
        CheckConstraint("calls_used >= 0", name="calls_used_not_negative"),
        CheckConstraint("payer_public_key ~ '^[0-9a-f]{64}$'", name="payer_public_key_hex64"),
    )


class TrialDailyCount(Base):
    """Trial calls one endpoint served on one UTC day (the anti-abuse daily cap)."""

    __tablename__ = "trial_daily_counts"

    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (CheckConstraint("calls >= 0", name="calls_not_negative"),)


class TrialCall(Base):
    """One free trial call: signed by the buyer key over a single-use nonce. No settlement, no fee."""

    __tablename__ = "trial_calls"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usage_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trial_usages.id", ondelete="CASCADE"), nullable=False
    )
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    nonce: Mapped[str] = mapped_column(String(32), nullable=False)
    payer_address: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default=TRIAL_CALL_USED, server_default=TRIAL_CALL_USED
    )
    request_method: Mapped[str] = mapped_column(String(10), nullable=False)
    request_path: Mapped[str] = mapped_column(Text, nullable=False)
    body_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    upstream_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_trial_calls_nonce", "nonce", unique=True),
        Index("ix_trial_calls_usage_id", "usage_id"),
        Index("ix_trial_calls_endpoint_created", "endpoint_id", "created_at"),
        Index("ix_trial_calls_merchant_created", "merchant_id", "created_at"),
        CheckConstraint("nonce ~ '^[0-9a-f]{32}$'", name="nonce_hex32"),
        CheckConstraint("body_hash ~ '^[0-9a-f]{64}$'", name="body_hash_hex64"),
        CheckConstraint("status IN ('used', 'refunded')", name="status_known"),
        CheckConstraint("(status = 'refunded') = (refunded_at IS NOT NULL)", name="refunded_at_iff_refunded"),
    )


# ---------------------------------------------------------------- merchant webhooks (CONTRACT v2.12)

WEBHOOK_DELIVERY_PENDING = "pending"
WEBHOOK_DELIVERY_DELIVERING = "delivering"
WEBHOOK_DELIVERY_SUCCEEDED = "succeeded"
WEBHOOK_DELIVERY_DEAD = "dead"
WEBHOOK_EVENT_TYPES: tuple[str, ...] = (
    "payment.settled",
    "prepaid.deposit",
    "prepaid.debit",
    "trial.used",
    "endpoint.created",
    "endpoint.updated",
    # CONTRACT v2.13
    "prepaid.refund.requested",
    "prepaid.refund.paid",
    "prepaid.refund.rejected",
    "prepaid.refund.cancelled",
    "prepaid.refund.payout_reverted",
    "prepaid.credit.expired",
    "prepaid.credit.failed_delivery",
    "prepaid.credit.failed_delivery_shortfall",
    # kasgate-channels-v1
    "channel.opened",
    "channel.closed",
    "channel.refunded",
    # KasGate Pay merchant ops (Wave 3, TN10)
    "pay.kas_confirmed",
    "pay.stablecoin_settled",
    "pay.reconciled",
    "pay.refund_created",
    "pay.refund_completed",
    # KasGate Pay v2 plain-language lifecycle events (existing pay.* events are unchanged)
    "payment.detected",
    "payment.confirmed",
    "settlement.completed",
    "payment.expired",
)
WEBHOOK_TEST_EVENT = "webhook.test"
WEBHOOK_EVENT_TYPES_SQL = ", ".join(f"'{name}'" for name in (*WEBHOOK_EVENT_TYPES, WEBHOOK_TEST_EVENT))


class Webhook(TimestampMixin, Base):
    """A merchant's HTTPS webhook. The HMAC secret is stored Fernet-encrypted and is never returned after creation."""

    __tablename__ = "webhooks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
    event_types: Mapped[list[str]] = mapped_column(ARRAY(String(40)), nullable=False)
    secret_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    secret_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")

    __table_args__ = (
        Index("ix_webhooks_merchant_id", "merchant_id"),
        CheckConstraint("cardinality(event_types) > 0", name="event_types_not_empty"),
        CheckConstraint("url LIKE 'https://%'", name="url_https"),
    )


class WebhookEvent(Base):
    """One merchant event in the outbox. `event_id` is the idempotency key receivers dedupe on."""

    __tablename__ = "webhook_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[str] = mapped_column(String(36), nullable=False)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_webhook_events_event_id", "event_id", unique=True),
        Index("ix_webhook_events_merchant_created", "merchant_id", "created_at"),
        CheckConstraint("event_id ~ '^evt_[0-9a-f]{32}$'", name="event_id_format"),
        CheckConstraint(f"event_type IN ({WEBHOOK_EVENT_TYPES_SQL})", name="event_type_known"),
    )


class WebhookDelivery(Base):
    """One (event, webhook) delivery with its retry state: pending -> delivering -> succeeded | pending | dead."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_pk: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("webhook_events.id", ondelete="CASCADE"), nullable=False
    )
    webhook_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("webhooks.id", ondelete="CASCADE"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=WEBHOOK_DELIVERY_PENDING, server_default=WEBHOOK_DELIVERY_PENDING
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_webhook_deliveries_event_pk_webhook_id", "event_pk", "webhook_id", unique=True),
        Index("ix_webhook_deliveries_webhook_created", "webhook_id", "created_at"),
        Index("ix_webhook_deliveries_merchant_created", "merchant_id", "created_at"),
        Index(
            "ix_webhook_deliveries_due",
            "next_attempt_at",
            postgresql_where="status IN ('pending', 'delivering')",
        ),
        CheckConstraint("status IN ('pending', 'delivering', 'succeeded', 'dead')", name="status_known"),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint("(status = 'succeeded') = (delivered_at IS NOT NULL)", name="delivered_at_iff_succeeded"),
    )


class SellerReputation(Base):
    """kasgate-reputation-v1: one row per seller (endpoint_slug NULL) and per endpoint, rebuilt every 15 minutes."""

    __tablename__ = "seller_reputation"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    seller_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    endpoint_slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    success_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    counted_calls_30d: Mapped[int] = mapped_column(Integer, nullable=False)
    distinct_payers_30d: Mapped[int] = mapped_column(Integer, nullable=False)
    tenure_days: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        Index("ix_seller_reputation_seller_id", "seller_id"),
        Index("ix_seller_reputation_endpoint_slug", "endpoint_slug"),
        Index("uq_seller_reputation_seller_endpoint", "seller_id", "endpoint_slug", unique=True),
        Index(
            "uq_seller_reputation_seller_level",
            "seller_id",
            unique=True,
            postgresql_where="endpoint_slug IS NULL",
            sqlite_where=text("endpoint_slug IS NULL"),
        ),
        CheckConstraint("score IS NULL OR score BETWEEN 0 AND 100", name="score_range"),
    )


class ChannelStatus(enum.StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    REFUNDED = "refunded"


class Channel(TimestampMixin, Base):
    """kasgate-channels-v1 (testnet-10): one buyer -> merchant covenant channel, inserted only from 02's VerifiedOpen.

    `last_*` is the highest accepted voucher; it is written under a row lock and committed before the upstream call.
    `script_public_key`, `merchant_pubkey` and `price_sompi` are snapshots taken at open.
    """

    __tablename__ = "channels"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    covenant_id: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    buyer_pubkey: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    capacity_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    funding_tx_id: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    output_index: Mapped[int] = mapped_column(Integer, nullable=False)
    open_daa: Mapped[int] = mapped_column(BigInteger, nullable=False)
    timeout_daa: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_sequence: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    last_settled_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    last_voucher_sig: Mapped[str | None] = mapped_column(CHAR(128), nullable=True)
    status: Mapped[ChannelStatus] = mapped_column(
        Enum(ChannelStatus, name="channel_status", values_callable=lambda e: [m.value for m in e]),
        nullable=False,
        default=ChannelStatus.OPEN,
        server_default="open",
    )
    close_tx_id: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    script_public_key: Mapped[str] = mapped_column(Text, nullable=False)
    merchant_pubkey: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    price_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # kasgate-private-402-v1 (0018): the HD index of this channel's derived merchant address (Phase 4A PR 3), unique
    # per slug (0019). Merchant-facing only: never part of the buyer-facing channel params.
    private_hd_index: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        Index("ix_channels_covenant_id", "covenant_id", unique=True),
        Index("ix_channels_slug", "slug"),
        Index("ix_channels_merchant_id", "merchant_id"),
        Index("uq_channels_funding_tx_id_output_index", "funding_tx_id", "output_index", unique=True),
        Index("ix_channels_close_tx_id", "close_tx_id"),
        Index(
            "uq_channels_slug_private_hd_index",
            "slug",
            "private_hd_index",
            unique=True,
            postgresql_where="private_hd_index IS NOT NULL",
        ),
        Index("ix_channels_open", "covenant_id", postgresql_where="status = 'open'"),
        # Operator statement window (P3 0016): closed/refunded channels by updated_at.
        Index(
            "ix_channels_merchant_updated",
            "merchant_id",
            "updated_at",
            postgresql_where="status IN ('closed', 'refunded') AND close_tx_id IS NOT NULL",
        ),
        CheckConstraint("last_settled_sompi <= capacity_sompi", name="settled_within_capacity"),
        CheckConstraint("last_sequence >= 0", name="sequence_not_negative"),
        CheckConstraint(
            f"private_hd_index IS NULL OR private_hd_index BETWEEN 0 AND {PRIVATE_HD_INDEX_MAX}",
            name="private_hd_index",
        ),
    )


class PrivateHdXpubUse(Base):
    """kasgate-private-402-v1 (0020): every account xpub identity ever saved on an endpoint, kept permanently.

    Keyed by the decoded identity (version bytes dropped, so kpub and ktub forms of one key are one row) and owned by
    the first endpoint that saved it. Rows are never deleted or reassigned, so an xpub that leaves its endpoint (cleared
    or replaced) can never be saved on a different endpoint and restart at index 0.
    """

    __tablename__ = "private_hd_xpub_uses"

    identity: Mapped[bytes] = mapped_column(LargeBinary, primary_key=True)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# ---------------------------------------------------------------- KasGate Pay merchant ops (0021, TN10 only)

PAY_RECONCILIATION_STATUSES: tuple[str, ...] = ("pending", "kas_confirmed", "stablecoin_settled", "reconciled")
PAY_REFUND_AWAITING_PAYOUT = "awaiting_payout"
PAY_REFUND_COMPLETED = "completed"
PAY_REFUND_STATUSES: tuple[str, ...] = (PAY_REFUND_AWAITING_PAYOUT, PAY_REFUND_COMPLETED)
PAY_SETTLEMENT_MODES: tuple[str, ...] = ("l1", "tn10_sandbox")
PAY_REFUND_ASSETS: tuple[str, ...] = ("KAS", "USDC", "USDT")


def _sql_in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class PayOrder(TimestampMixin, Base):
    """Durable record of one KasGate Pay checkout session of a registered merchant (Redis stays the fast path).

    Strictly non-custodial: the buyer pays the merchant (direct KAS) or the TN10 sandbox bridge; KasGate only records.
    Upserted on create, confirm/settle and reconcile; refund totals move only when a refund payout is completed.
    """

    __tablename__ = "pay_orders"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[str] = mapped_column(String(40), nullable=False)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    invoice_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    reconciliation_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending", server_default="pending"
    )
    demo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # True only when the session was created with the merchant's own API key; False for settled auto.js checkouts that
    # named a registered merchant_id without authenticating (their signed receipts say so too).
    merchant_authenticated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    settlement_asset: Mapped[str] = mapped_column(String(10), nullable=False)
    settlement_chain: Mapped[str] = mapped_column(String(16), nullable=False)
    rail: Mapped[str] = mapped_column(String(32), nullable=False)
    settlement_address: Mapped[str] = mapped_column(String(128), nullable=False)
    deposit_address: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    gross_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kas_usd_rate: Mapped[Decimal] = mapped_column(Numeric(20, 8), nullable=False)
    platform_fee_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform_fee_usd: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    net_settlement_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    net_settlement_usd: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    line_items: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    customer_refund_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payer_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    kas_tx_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    settlement_tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    settlement_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    receipt_id: Mapped[str] = mapped_column(String(40), nullable=False)
    receipt_proof: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    itemized_receipt: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    rate_locked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rate_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refund_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    refunded_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    refunded_usd: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False, default=0, server_default="0")
    # Pay v2: the shareable payment link this checkout session was opened from (None for ordinary sessions).
    pay_link_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pay_links.id", ondelete="SET NULL"), nullable=True
    )
    # Local-currency pricing snapshot. None on orders recorded before this release.
    price_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    fiat_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    usd_fiat_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    filing_currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    kas_filing_rate_at_sale: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)

    __table_args__ = (
        Index("ix_pay_orders_pay_link_id", "pay_link_id"),
        Index("ix_pay_orders_session_id", "session_id", unique=True),
        Index("ix_pay_orders_receipt_id", "receipt_id", unique=True),
        Index("ix_pay_orders_kas_tx_id", "kas_tx_id", unique=True, postgresql_where="kas_tx_id IS NOT NULL"),
        Index("ix_pay_orders_merchant_id", "merchant_id"),
        Index("ix_pay_orders_merchant_created", "merchant_id", "created_at"),
        Index("ix_pay_orders_order_id", "order_id"),
        Index("ix_pay_orders_reconciliation_status", "reconciliation_status"),
        Index("ix_pay_orders_created_at", "created_at"),
        CheckConstraint("status IN ('pending', 'settled')", name="status_known"),
        CheckConstraint(
            f"reconciliation_status IN ({_sql_in(PAY_RECONCILIATION_STATUSES)})", name="reconciliation_status_known"
        ),
        CheckConstraint(
            f"settlement_mode IS NULL OR settlement_mode IN ({_sql_in(PAY_SETTLEMENT_MODES)})",
            name="settlement_mode_known",
        ),
        CheckConstraint("gross_sompi > 0", name="gross_positive"),
        CheckConstraint("platform_fee_sompi BETWEEN 0 AND gross_sompi", name="fee_within_gross"),
        CheckConstraint("net_settlement_sompi = gross_sompi - platform_fee_sompi", name="net_is_gross_minus_fee"),
        CheckConstraint("refunded_sompi BETWEEN 0 AND gross_sompi", name="refunded_within_gross"),
        CheckConstraint("refunded_usd >= 0 AND refunded_usd <= amount_usd", name="refunded_usd_within_gross"),
        CheckConstraint("refund_count >= 0", name="refund_count_not_negative"),
    )


PAY_LINK_AMOUNT_MODES: tuple[str, ...] = ("fixed", "custom")
PAY_LINK_SETTLEMENT_ASSETS: tuple[str, ...] = ("KAS", "USDC", "USDT")


class PayLink(TimestampMixin, Base):
    """A shareable no-code KasGate Pay payment link of a merchant (fixed price or customer-entered amount).

    Opening a link creates an ordinary non-custodial Pay checkout session bound to the link (pay_orders.pay_link_id).
    A single-use link (reusable = False) is completed exactly once, atomically, when a bound payment confirms.
    """

    __tablename__ = "pay_links"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    slug: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    amount_mode: Mapped[str] = mapped_column(String(8), nullable=False)
    fiat_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    min_fiat_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    max_fiat_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2), nullable=True)
    fiat_currency: Mapped[str] = mapped_column(String(8), nullable=False, default="USD", server_default="USD")
    settlement_asset: Mapped[str] = mapped_column(String(8), nullable=False, default="KAS", server_default="KAS")
    reusable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The checkout session whose payment completed a single-use link (a second session can then be refused).
    completed_session_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_pay_links_slug", "slug", unique=True),
        Index("ix_pay_links_merchant_id", "merchant_id"),
        Index("ix_pay_links_merchant_created", "merchant_id", "created_at"),
        CheckConstraint("slug ~ '^[a-z0-9]([a-z0-9-]{0,62}[a-z0-9])?$'", name="slug_format"),
        CheckConstraint("length(btrim(title)) > 0", name="title_not_empty"),
        CheckConstraint(f"amount_mode IN ({_sql_in(PAY_LINK_AMOUNT_MODES)})", name="amount_mode_known"),
        CheckConstraint(f"settlement_asset IN ({_sql_in(PAY_LINK_SETTLEMENT_ASSETS)})", name="settlement_asset_known"),
        CheckConstraint(
            "(amount_mode = 'fixed' AND fiat_amount IS NOT NULL AND fiat_amount > 0)"
            " OR (amount_mode = 'custom' AND fiat_amount IS NULL)",
            name="fixed_has_amount",
        ),
        CheckConstraint(
            "amount_mode = 'custom' OR (min_fiat_amount IS NULL AND max_fiat_amount IS NULL)",
            name="bounds_custom_only",
        ),
        CheckConstraint(
            "(min_fiat_amount IS NULL OR min_fiat_amount > 0) AND (max_fiat_amount IS NULL OR max_fiat_amount > 0)",
            name="bounds_positive",
        ),
        CheckConstraint(
            "min_fiat_amount IS NULL OR max_fiat_amount IS NULL OR min_fiat_amount <= max_fiat_amount",
            name="bounds_ordered",
        ),
    )


class PayRefund(TimestampMixin, Base):
    """A merchant's full or partial refund of a settled Pay order. KasGate never holds or moves the funds: the
    merchant pays `recipient_address` from their own wallet and posts the payout tx (or a TN10 sandbox simulation)."""

    __tablename__ = "pay_refunds"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    refund_id: Mapped[str] = mapped_column(String(40), nullable=False)
    pay_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pay_orders.id", ondelete="CASCADE"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=PAY_REFUND_AWAITING_PAYOUT, server_default=PAY_REFUND_AWAITING_PAYOUT
    )
    asset: Mapped[str] = mapped_column(String(8), nullable=False)
    chain: Mapped[str] = mapped_column(String(16), nullable=False)
    refund_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    refund_usd: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    recipient_address: Mapped[str] = mapped_column(String(128), nullable=False)
    payout_uri: Mapped[str] = mapped_column(Text, nullable=False)
    memo: Mapped[str] = mapped_column(String(80), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at_daa: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    settlement_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    refund_receipt: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refund_kas_usd_rate: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)
    kas_filing_rate_at_refund: Mapped[Decimal | None] = mapped_column(Numeric(20, 8), nullable=True)

    __table_args__ = (
        Index("ix_pay_refunds_refund_id", "refund_id", unique=True),
        Index("ix_pay_refunds_tx_hash", "tx_hash", unique=True, postgresql_where="tx_hash IS NOT NULL"),
        Index("ix_pay_refunds_pay_order_id", "pay_order_id"),
        Index("ix_pay_refunds_merchant_created", "merchant_id", "created_at"),
        CheckConstraint(f"status IN ({_sql_in(PAY_REFUND_STATUSES)})", name="status_known"),
        CheckConstraint(f"asset IN ({_sql_in(PAY_REFUND_ASSETS)})", name="asset_known"),
        CheckConstraint(
            f"settlement_mode IS NULL OR settlement_mode IN ({_sql_in(PAY_SETTLEMENT_MODES)})",
            name="settlement_mode_known",
        ),
        CheckConstraint("refund_sompi > 0", name="refund_sompi_positive"),
        CheckConstraint("refund_usd >= 0", name="refund_usd_not_negative"),
        CheckConstraint(
            "(status = 'completed') = (completed_at IS NOT NULL AND tx_hash IS NOT NULL)", name="completed_has_payout"
        ),
    )


# ---------------------------------------------------------------- chain marker (0022, Wave 4A)


class ChainMeta(Base):
    """Single row (id = 1) naming the Kaspa network this database belongs to; written on first boot and asserted on
    every boot by app/chain_guard.py, so a gateway can never run against another network's database."""

    __tablename__ = "chain_meta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    network: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint("network <> ''", name="network_not_empty"),
    )


# ---------------------------------------------------------------- stablecoin settlements (0023, Wave 4B)

STABLECOIN_RAILS: tuple[str, ...] = ("base:usdc", "base:usdt", "bnb:usdt", "solana:usdt", "tron:usdt")
STABLECOIN_PROVIDERS: tuple[str, ...] = ("mock", "changenow", "changelly")
STABLECOIN_STATUSES: tuple[str, ...] = (
    "created",
    "waiting",
    "confirming",
    "exchanging",
    "sending",
    "finished",
    "failed",
    "refunded",
    "expired",
)


class StablecoinSettlement(TimestampMixin, Base):
    """One non-custodial KAS -> USDC/USDT settlement of a KasGate Pay order (1:1 with pay_orders).

    The buyer's single Kaspa L1 transaction pays `swap_input_sompi` to the provider's `swap_deposit_address` (Output 1)
    and `protocol_fee_sompi` to the treasury (Output 2); the provider pays the merchant exactly `merchant_payout_usd`.
    3-hash reconciliation: `buyer_kas_txid`, `swap_order_id` / `swap_tx_hash` and `merchant_stablecoin_tx_hash`.
    """

    __tablename__ = "stablecoin_settlements"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pay_order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pay_orders.id", ondelete="CASCADE"), nullable=False
    )
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    network: Mapped[str] = mapped_column(String(32), nullable=False)
    rail: Mapped[str] = mapped_column(String(16), nullable=False)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="created", server_default="created")
    provider_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    merchant_payout_usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    merchant_payout_address: Mapped[str] = mapped_column(String(128), nullable=False)
    buyer_refund_address: Mapped[str] = mapped_column(String(128), nullable=False)
    swap_deposit_address: Mapped[str] = mapped_column(String(128), nullable=False)
    treasury_address: Mapped[str] = mapped_column(String(128), nullable=False)
    swap_input_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    protocol_fee_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_buyer_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    oracle_kas_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)
    oracle_sources_used: Mapped[int] = mapped_column(Integer, nullable=False)
    oracle_dispersion_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    spread_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    rate_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    quote_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    buyer_kas_txid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    swap_order_id: Mapped[str] = mapped_column(String(128), nullable=False)
    swap_tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    merchant_stablecoin_tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    receipt_proof: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_stablecoin_settlements_pay_order_id", "pay_order_id", unique=True),
        Index("ix_stablecoin_settlements_merchant_id", "merchant_id"),
        Index("ix_stablecoin_settlements_created_at", "created_at"),
        Index("ix_stablecoin_settlements_status", "status"),
        Index(
            "ix_stablecoin_settlements_buyer_kas_txid",
            "buyer_kas_txid",
            unique=True,
            postgresql_where="buyer_kas_txid IS NOT NULL",
        ),
        Index("ix_stablecoin_settlements_provider_swap_order_id", "provider", "swap_order_id", unique=True),
        Index(
            "uq_stablecoin_settlements_rail_payout_hash",
            "rail",
            "merchant_stablecoin_tx_hash",
            unique=True,
            postgresql_where="merchant_stablecoin_tx_hash IS NOT NULL",
        ),
        CheckConstraint(f"rail IN ({_sql_in(STABLECOIN_RAILS)})", name="rail_known"),
        CheckConstraint(f"provider IN ({_sql_in(STABLECOIN_PROVIDERS)})", name="provider_known"),
        CheckConstraint(f"status IN ({_sql_in(STABLECOIN_STATUSES)})", name="status_known"),
        CheckConstraint("merchant_payout_usd > 0", name="payout_positive"),
        CheckConstraint("swap_input_sompi > 0 AND protocol_fee_sompi >= 0", name="outputs_positive"),
        CheckConstraint("total_buyer_sompi = swap_input_sompi + protocol_fee_sompi", name="total_is_sum"),
        CheckConstraint("oracle_kas_usd > 0", name="oracle_positive"),
        CheckConstraint("spread_bps >= 0 AND oracle_dispersion_bps >= 0", name="bps_not_negative"),
        CheckConstraint("buyer_refund_address <> treasury_address", name="refund_not_treasury"),
        CheckConstraint("buyer_refund_address <> swap_deposit_address", name="refund_not_deposit"),
        CheckConstraint("(status = 'finished') = (settled_at IS NOT NULL)", name="finished_has_settled_at"),
        CheckConstraint(
            "settled_at IS NULL OR (buyer_kas_txid IS NOT NULL AND merchant_stablecoin_tx_hash IS NOT NULL)",
            name="settled_has_three_hashes",
        ),
    )


class PosStaffPin(TimestampMixin, Base):
    """A merchant's counter-mode POS staff PIN (read-only unlock credential; never grants owner access)."""

    __tablename__ = "pos_staff_pins"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    pin_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    # Keyed HMAC-SHA256 lookup of (merchant_id, pin); lets unlock find the single candidate with one query.
    pin_lookup_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_pos_staff_pins_merchant_id", "merchant_id"),
        Index("ix_pos_staff_pins_merchant_active", "merchant_id", "is_active"),
        # One active PIN value per merchant; a deactivated PIN frees its value for re-use.
        Index(
            "uq_pos_staff_pins_merchant_lookup_active",
            "merchant_id",
            "pin_lookup_hash",
            unique=True,
            postgresql_where=text("is_active"),
        ),
        CheckConstraint("length(btrim(label)) > 0", name="label_not_empty"),
    )


OFFRAMP_TRIGGER_EVENTS: tuple[str, ...] = ("payment.confirmed", "settlement.completed")


class MerchantOfframpConfig(TimestampMixin, Base):
    """Merchant non-custodial fiat off-ramp partner webhook configuration (Pay v2 Phase C)."""

    __tablename__ = "merchant_offramp_configs"

    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    provider: Mapped[str | None] = mapped_column(String(64), nullable=True)
    webhook_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    auto_trigger_events: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: ["settlement.completed"],
        server_default=text("""'["settlement.completed"]'::jsonb"""),
    )
    min_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)

    __table_args__ = (CheckConstraint("min_usd IS NULL OR min_usd >= 0", name="min_usd_non_negative"),)


PAYOUT_MODES: tuple[str, ...] = ("kas", "stablecoin")
PAYOUT_SETTLEMENT_ASSETS: tuple[str, ...] = ("usdc:base", "usdt:base", "usdt:bnb", "usdt:solana")


class MerchantPayoutProfile(Base):
    __tablename__ = "merchant_payout_profiles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    payout_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="kas", server_default="kas")
    settlement_asset: Mapped[str | None] = mapped_column(String(32), nullable=True)
    settlement_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(f"payout_mode IN ({_sql_list(PAYOUT_MODES)})", name="payout_mode_valid"),
        CheckConstraint(
            f"settlement_asset IS NULL OR settlement_asset IN ({_sql_list(PAYOUT_SETTLEMENT_ASSETS)})",
            name="settlement_asset_valid",
        ),
        CheckConstraint("(settlement_asset IS NULL) = (settlement_address IS NULL)", name="settlement_pair"),
    )


class MerchantPasskey(Base):
    __tablename__ = "merchant_passkeys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    credential_id: Mapped[str] = mapped_column(String(512), nullable=False)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_merchant_passkeys_merchant_id", "merchant_id"),
        Index("ix_merchant_passkeys_credential_id", "credential_id", unique=True),
        CheckConstraint("sign_count >= 0", name="sign_count_non_negative"),
    )


class EndpointPriceHistory(Base):
    """Historical log of seller endpoint price changes for spike detection and cooldown enforcement."""

    __tablename__ = "endpoint_price_history"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False
    )
    old_price_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    new_price_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pct_change_bps: Mapped[int] = mapped_column(BigInteger, nullable=False)
    spike_flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_endpoint_price_history_endpoint_id", "endpoint_id"),
        Index("ix_endpoint_price_history_endpoint_created", "endpoint_id", "created_at"),
    )


class EndpointDispute(Base):
    """Verified receipt-backed dispute with strict replay protection and distinct-payer sybil resistance."""

    __tablename__ = "endpoint_disputes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    endpoint_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("endpoints.id", ondelete="CASCADE"), nullable=False
    )
    receipt_id: Mapped[str] = mapped_column(String(64), nullable=False)
    payment_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    txid: Mapped[str] = mapped_column(String(128), nullable=False)
    payer_key: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    receipt_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        UniqueConstraint("receipt_id", name="uq_endpoint_disputes_receipt_id"),
        UniqueConstraint("txid", name="uq_endpoint_disputes_txid"),
        UniqueConstraint("payment_id", "txid", name="uq_endpoint_disputes_payment_txid"),
        Index("ix_endpoint_disputes_endpoint_id", "endpoint_id"),
        Index("ix_endpoint_disputes_payment_id", "payment_id"),
        Index("ix_endpoint_disputes_payer_key", "payer_key"),
        Index("ix_endpoint_disputes_endpoint_created", "endpoint_id", "created_at"),
    )


SHOWCASE_STATUSES: tuple[str, ...] = ("draft", "pending", "approved", "rejected")
SHOWCASE_CHANNEL_TYPES: tuple[str, ...] = ("online_store", "shopify", "woocommerce", "brick_and_mortar", "website")
SHOWCASE_CATEGORIES: tuple[str, ...] = (
    "retail",
    "food-and-drink",
    "digital-goods",
    "services",
    "hospitality",
    "gaming",
    "other",
)


class MerchantShowcaseProfile(TimestampMixin, Base):
    """Opt-in "Merchants Accepting KasGate" showcase profile of one merchant (1:1 with merchants).

    Public only while opted_in is true, status is approved, and the owning merchant's email is verified.
    Merchants never write status, reviewed_at, reviewed_by_merchant_id or rejection_reason.
    """

    __tablename__ = "merchant_showcase_profiles"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    opted_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default="draft")
    business_name: Mapped[str] = mapped_column(String(120), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    channel_type: Mapped[str] = mapped_column(String(32), nullable=False)
    website_url: Mapped[str] = mapped_column(String(500), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    short_description: Mapped[str] = mapped_column(String(240), nullable=False)
    city: Mapped[str | None] = mapped_column(String(80), nullable=True)
    country: Mapped[str | None] = mapped_column(String(80), nullable=True)
    logo_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    pay_link_slug: Mapped[str | None] = mapped_column(String(100), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reviewed_by_merchant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="SET NULL"), nullable=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(String(300), nullable=True)

    __table_args__ = (
        Index(
            "ix_merchant_showcase_profiles_public",
            "opted_in",
            "status",
            "category",
            "channel_type",
        ),
        CheckConstraint(f"status IN ({_sql_in(SHOWCASE_STATUSES)})", name="status_known"),
        CheckConstraint(f"channel_type IN ({_sql_in(SHOWCASE_CHANNEL_TYPES)})", name="channel_type_known"),
        CheckConstraint(f"category IN ({_sql_in(SHOWCASE_CATEGORIES)})", name="category_known"),
        CheckConstraint("website_url LIKE 'https://%'", name="website_url_https"),
        CheckConstraint("logo_url IS NULL OR logo_url LIKE 'https://%'", name="logo_url_https"),
    )


L1_WEBHOOK_EVENTS: tuple[str, ...] = ("utxo.incoming", "utxo.outgoing", "utxo.confirmed")
L1_WEBHOOK_TEST_EVENT = "l1.webhook.test"
L1_WEBHOOK_STATUSES: tuple[str, ...] = ("active", "paused", "disabled")
L1_WEBHOOK_BILLING_MODES: tuple[str, ...] = ("prepaid", "402")
L1_WEBHOOK_DELIVERY_STATUSES: tuple[str, ...] = ("pending", "delivered", "failed", "dead")

_JSONB_COMPAT = JSON().with_variant(JSONB(), "postgresql")


class L1WebhookSubscription(TimestampMixin, Base):
    """Real-time Kaspa L1 address webhook subscription owned by a merchant."""

    __tablename__ = "l1_webhook_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    address: Mapped[str] = mapped_column(String(128), nullable=False)
    target_url: Mapped[str] = mapped_column(String(500), nullable=False)
    secret_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    events: Mapped[list[str]] = mapped_column(_JSONB_COMPAT, nullable=False)
    min_confirmations: Mapped[int] = mapped_column(Integer, nullable=False, default=10, server_default="10")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active", server_default="active")
    last_utxo_snapshot: Mapped[dict[str, Any]] = mapped_column(
        _JSONB_COMPAT, nullable=False, default=dict, server_default=text("'{}'")
    )
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    billing_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="402", server_default="402")
    paid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deliveries_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    deliveries_quota: Mapped[int] = mapped_column(Integer, nullable=False, default=1000, server_default="1000")
    # Durable replay protection for the create payment: the verified L1 tx id (402 billing) and the payment nonce
    # (the 402 challenge nonce, or the prepaid debit nonce). Unique, so a replay is refused even if Redis is flushed.
    payment_tx_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    payment_nonce: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)

    __table_args__ = (
        Index("ix_l1_webhook_subscriptions_status_paid_until", "status", "paid_until"),
        Index("ix_l1_webhook_subscriptions_merchant_status", "merchant_id", "status"),
        CheckConstraint(f"status IN ({_sql_in(L1_WEBHOOK_STATUSES)})", name="status_known"),
        CheckConstraint(f"billing_mode IN ({_sql_in(L1_WEBHOOK_BILLING_MODES)})", name="billing_mode_known"),
        CheckConstraint("min_confirmations >= 1 AND min_confirmations <= 1000", name="min_confirmations_range"),
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures_nonneg"),
        CheckConstraint("deliveries_used >= 0 AND deliveries_quota >= 0", name="quota_nonneg"),
        CheckConstraint("target_url LIKE 'https://%'", name="target_url_https"),
    )


class L1WebhookDelivery(TimestampMixin, Base):
    """Idempotent outbound delivery record for an L1 webhook subscription."""

    __tablename__ = "l1_webhook_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    subscription_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("l1_webhook_subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[str] = mapped_column(String(160), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(_JSONB_COMPAT, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("subscription_id", "event_id"),
        Index("ix_l1_webhook_deliveries_status_next_attempt", "status", "next_attempt_at"),
        Index("ix_l1_webhook_deliveries_sub_created", "subscription_id", "created_at"),
        CheckConstraint(f"status IN ({_sql_in(L1_WEBHOOK_DELIVERY_STATUSES)})", name="status_known"),
        CheckConstraint("attempts >= 0", name="attempts_nonneg"),
    )


AGENT_BUDGET_KEY_PREFIX = "kgb_"
AGENT_BUDGET_STATUS_ACTIVE = "active"
AGENT_BUDGET_STATUS_REVOKED = "revoked"
AGENT_BUDGET_STATUS_EXPIRED = "expired"
AGENT_BUDGET_STATUSES: tuple[str, ...] = (
    AGENT_BUDGET_STATUS_ACTIVE,
    AGENT_BUDGET_STATUS_REVOKED,
    AGENT_BUDGET_STATUS_EXPIRED,
)


class AgentBudgetKey(Base):
    """Scoped agent spending key (kgb_...) with per-call, daily, and total sompi limits."""

    __tablename__ = "agent_budget_keys"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    max_per_call_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    daily_limit_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_limit_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    spent_today_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    spent_today_date: Mapped[str] = mapped_column(String(10), nullable=False)
    spent_total_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    allowed_endpoint_slugs: Mapped[list[str] | None] = mapped_column(_JSONB_COMPAT, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=AGENT_BUDGET_STATUS_ACTIVE, server_default=AGENT_BUDGET_STATUS_ACTIVE
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_agent_budget_keys_key_hash", "key_hash", unique=True),
        Index("ix_agent_budget_keys_merchant_id_status", "merchant_id", "status"),
        Index("ix_agent_budget_keys_merchant_created", "merchant_id", "created_at"),
        CheckConstraint(f"status IN ({_sql_in(AGENT_BUDGET_STATUSES)})", name="status_known"),
        CheckConstraint(
            "max_per_call_sompi > 0 AND daily_limit_sompi > 0 AND total_limit_sompi > 0",
            name="caps_positive",
        ),
        CheckConstraint(
            "max_per_call_sompi <= daily_limit_sompi AND daily_limit_sompi <= total_limit_sompi",
            name="caps_ordered",
        ),
        CheckConstraint(
            "spent_today_sompi >= 0 AND spent_total_sompi >= 0",
            name="spend_nonneg",
        ),
    )


# ---------------------------------------------------------------- guided store setup (GateKeeper onboarding, Phase 1A)

ONBOARDING_PLATFORMS: tuple[str, ...] = ("woocommerce", "shopify")
ONBOARDING_SHOPIFY_MODES: tuple[str, ...] = ("pay_link", "partner_bridge")
ONBOARDING_ENVIRONMENTS: tuple[str, ...] = ("testnet", "mainnet")
ONBOARDING_STATES: tuple[str, ...] = (
    "created",
    "recon_complete",
    "awaiting_plugin_install",
    "ownership_verified",
    "applied_testnet",
    "testnet_verified",
    "completed",
    "rolled_back",
    "partial_rollback",
    "halted_human_handoff",
    "expired",
)
ONBOARDING_ACTORS: tuple[str, ...] = ("merchant", "system")
ONBOARDING_ACTION_STATUSES: tuple[str, ...] = ("ok", "error", "halted", "skipped")


class OnboardingSession(TimestampMixin, Base):
    """One guided store setup session of a merchant. Transient store credentials are AES-256-GCM encrypted and wiped
    on every terminal state; `encrypted_creds_blob` is never serialized into a response."""

    __tablename__ = "onboarding_sessions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    merchant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("merchants.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    shopify_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False, default="testnet", server_default="testnet")
    store_url: Mapped[str] = mapped_column(String(500), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="created", server_default="created")
    current_step: Mapped[str] = mapped_column(String(64), nullable=False, default="recon", server_default="recon")
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    ownership_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    testnet_tx_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    encrypted_creds_blob: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    creds_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pending_approval_json: Mapped[dict[str, Any] | None] = mapped_column(_JSONB_COMPAT, nullable=True)
    handoff_reference_id: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    handoff_bundle_json: Mapped[dict[str, Any] | None] = mapped_column(_JSONB_COMPAT, nullable=True)

    __table_args__ = (
        Index("ix_onboarding_sessions_merchant_id", "merchant_id"),
        Index("ix_onboarding_sessions_merchant_created", "merchant_id", "created_at"),
        Index("ix_onboarding_sessions_merchant_state", "merchant_id", "state"),
        CheckConstraint(f"platform IN ({_sql_in(ONBOARDING_PLATFORMS)})", name="platform_known"),
        CheckConstraint(
            f"shopify_mode IS NULL OR shopify_mode IN ({_sql_in(ONBOARDING_SHOPIFY_MODES)})",
            name="shopify_mode_known",
        ),
        CheckConstraint(f"environment IN ({_sql_in(ONBOARDING_ENVIRONMENTS)})", name="environment_known"),
        CheckConstraint(f"state IN ({_sql_in(ONBOARDING_STATES)})", name="state_known"),
        CheckConstraint("consecutive_failures >= 0", name="failures_nonneg"),
    )


class OnboardingActionLog(Base):
    """Append-only, secret-free audit trail of one onboarding session. Application code only ever INSERTs rows."""

    __tablename__ = "onboarding_action_log"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("onboarding_sessions.id"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    actor: Mapped[str] = mapped_column(String(32), nullable=False)
    action_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target: Mapped[str] = mapped_column(String(256), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    summary: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_onboarding_action_log_session_id", "session_id"),
        UniqueConstraint("session_id", "seq", name="uq_onboarding_action_log_session_id_seq"),
        CheckConstraint(f"actor IN ({_sql_in(ONBOARDING_ACTORS)})", name="actor_known"),
        CheckConstraint(f"status IN ({_sql_in(ONBOARDING_ACTION_STATUSES)})", name="status_known"),
    )


class OnboardingSnapshot(Base):
    """Before/after record of one resource changed by onboarding, replayed in reverse order by rollback.
    Snapshots hold no secrets (secret settings are recorded only as "set" or "unset")."""

    __tablename__ = "onboarding_snapshots"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("onboarding_sessions.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(256), nullable=False)
    before_json: Mapped[dict[str, Any] | None] = mapped_column(_JSONB_COMPAT, nullable=True)
    after_json: Mapped[dict[str, Any] | None] = mapped_column(_JSONB_COMPAT, nullable=True)
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_onboarding_snapshots_session_id", "session_id"),
        UniqueConstraint("session_id", "seq", name="uq_onboarding_snapshots_session_id_seq"),
    )


INVOICE_SWAP_SOURCES: Final[tuple[str, ...]] = ("web", "mcp", "x402")
INVOICE_SWAP_RAILS: Final[tuple[str, ...]] = ("base:usdc", "base:usdt", "bnb:usdt", "solana:usdt")
INVOICE_SWAP_CHAINS: Final[tuple[str, ...]] = ("base", "bnb", "solana")
INVOICE_SWAP_ASSETS: Final[tuple[str, ...]] = ("USDC", "USDT")
INVOICE_SWAP_PROVIDERS: Final[tuple[str, ...]] = ("mock", "live")
INVOICE_SWAP_STATUSES: Final[tuple[str, ...]] = (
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
)


class ExternalInvoiceQuote(Base):
    """Immutable fixed-output quote for paying an external invoice with KAS."""

    __tablename__ = "external_invoice_quotes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    network: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    rail: Mapped[str] = mapped_column(String(16), nullable=False)
    chain: Mapped[str] = mapped_column(String(16), nullable=False)
    asset: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_address: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_decimal: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_atomic: Mapped[Decimal] = mapped_column(Numeric(38, 0), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    refund_address: Mapped[str] = mapped_column(String(128), nullable=False)
    invoice_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    invoice_reference_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    invoice_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_rate_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    deposit_amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform_fee_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    total_buyer_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    oracle_kas_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)
    oracle_sources_used: Mapped[int] = mapped_column(Integer, nullable=False)
    oracle_dispersion_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    spread_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    send_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    test_scenario: Mapped[str | None] = mapped_column(String(32), nullable=True)
    consumed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_external_invoice_quotes_created_at", "created_at"),
        Index("ix_external_invoice_quotes_expires_at", "quote_expires_at"),
        CheckConstraint(f"source IN ({_sql_in(INVOICE_SWAP_SOURCES)})", name="source_known"),
        CheckConstraint(f"rail IN ({_sql_in(INVOICE_SWAP_RAILS)})", name="rail_known"),
        CheckConstraint(f"chain IN ({_sql_in(INVOICE_SWAP_CHAINS)})", name="chain_known"),
        CheckConstraint(f"asset IN ({_sql_in(INVOICE_SWAP_ASSETS)})", name="asset_known"),
        CheckConstraint(f"provider IN ({_sql_in(INVOICE_SWAP_PROVIDERS)})", name="provider_known"),
        CheckConstraint("amount_atomic > 0 AND amount_usd > 0", name="amount_positive"),
        CheckConstraint("deposit_amount_sompi > 0 AND platform_fee_sompi = 0", name="zero_platform_fee"),
        CheckConstraint("total_buyer_sompi = deposit_amount_sompi", name="total_equals_deposit"),
        CheckConstraint("oracle_kas_usd > 0 AND spread_bps >= 0", name="oracle_and_spread_valid"),
    )


class ExternalInvoicePayment(TimestampMixin, Base):
    """One non-custodial external invoice payment funded with KAS."""

    __tablename__ = "external_invoice_payments"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    quote_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("external_invoice_quotes.id", ondelete="RESTRICT"), nullable=False
    )
    network: Mapped[str] = mapped_column(String(32), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    rail: Mapped[str] = mapped_column(String(16), nullable=False)
    chain: Mapped[str] = mapped_column(String(16), nullable=False)
    asset: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_address: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_decimal: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_atomic: Mapped[Decimal] = mapped_column(Numeric(38, 0), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    refund_address: Mapped[str] = mapped_column(String(128), nullable=False)
    invoice_reference_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    invoice_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    store_domain: Mapped[str | None] = mapped_column(String(253), nullable=True)
    outreach_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    outreach_recorded: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    provider_order_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    deposit_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    deposit_amount_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform_fee_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    total_buyer_sompi: Mapped[int] = mapped_column(BigInteger, nullable=False)
    oracle_kas_usd: Mapped[Decimal] = mapped_column(Numeric(18, 8), nullable=False)
    spread_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    send_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    invoice_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    unpaid_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="creating", server_default="creating")
    partner_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    late_delivery: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    excess_payout: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    buyer_kas_txid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detected_sender_address: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payout_tx_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payout_output_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actual_output_atomic: Mapped[Decimal | None] = mapped_column(Numeric(38, 0), nullable=True)
    refund_txid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    refund_amount_sompi: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    idempotency_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    client_ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    test_scenario: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(300), nullable=True)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    monitor_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_external_invoice_payments_quote_id", "quote_id", unique=True),
        Index("ix_external_invoice_payments_idempotency_key_hash", "idempotency_key_hash", unique=True),
        Index("ix_external_invoice_payments_created_at", "created_at"),
        Index("ix_external_invoice_payments_status", "status"),
        Index("ix_external_invoice_payments_recipient", "recipient_address"),
        Index("ix_external_invoice_payments_client_ip_status", "client_ip_hash", "status"),
        Index(
            "uq_external_invoice_payments_network_kas_txid",
            "network",
            "buyer_kas_txid",
            unique=True,
            postgresql_where="buyer_kas_txid IS NOT NULL",
        ),
        Index(
            "uq_external_invoice_payments_provider_order",
            "provider",
            "provider_order_id",
            unique=True,
            postgresql_where="provider_order_id IS NOT NULL",
        ),
        Index(
            "uq_external_invoice_payments_destination_payout",
            "chain",
            "payout_tx_hash",
            "payout_output_index",
            unique=True,
            postgresql_where="payout_tx_hash IS NOT NULL",
        ),
        Index(
            "uq_external_invoice_payments_active_invoice",
            "network",
            "invoice_fingerprint",
            unique=True,
            postgresql_where="invoice_fingerprint IS NOT NULL AND status NOT IN ('expired', 'cancelled', 'refunded')",
        ),
        CheckConstraint(f"source IN ({_sql_in(INVOICE_SWAP_SOURCES)})", name="source_known"),
        CheckConstraint(f"rail IN ({_sql_in(INVOICE_SWAP_RAILS)})", name="rail_known"),
        CheckConstraint(f"chain IN ({_sql_in(INVOICE_SWAP_CHAINS)})", name="chain_known"),
        CheckConstraint(f"asset IN ({_sql_in(INVOICE_SWAP_ASSETS)})", name="asset_known"),
        CheckConstraint(f"provider IN ({_sql_in(INVOICE_SWAP_PROVIDERS)})", name="provider_known"),
        CheckConstraint(f"status IN ({_sql_in(INVOICE_SWAP_STATUSES)})", name="status_known"),
        CheckConstraint("amount_atomic > 0 AND amount_usd > 0", name="amount_positive"),
        CheckConstraint("deposit_amount_sompi > 0 AND platform_fee_sompi = 0", name="zero_platform_fee"),
        CheckConstraint("total_buyer_sompi = deposit_amount_sompi", name="total_equals_deposit"),
        CheckConstraint("refund_amount_sompi IS NULL OR refund_amount_sompi > 0", name="refund_positive"),
    )


class ExternalInvoiceEvent(Base):
    """Append-only state transitions for external invoice payments."""

    __tablename__ = "external_invoice_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("external_invoice_payments.id", ondelete="CASCADE"), nullable=False
    )
    from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_status: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[dict[str, Any] | None] = mapped_column(_JSONB_COMPAT, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    __table_args__ = (
        Index("ix_external_invoice_events_payment_id", "payment_id"),
        Index("ix_external_invoice_events_created_at", "created_at"),
    )


class MerchantOutreachLead(Base):
    """Aggregated public store domains opted in by buyers after verified mainnet delivery."""

    __tablename__ = "merchant_outreach_leads"

    domain: Mapped[str] = mapped_column(String(253), primary_key=True)
    first_seen_week: Mapped[date] = mapped_column(Date, nullable=False)
    last_seen_week: Mapped[date] = mapped_column(Date, nullable=False)
    seen_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_merchant_outreach_leads_last_seen_week", "last_seen_week"),
        CheckConstraint("seen_count >= 1", name="seen_count_positive"),
    )


class OutreachSuppression(Base):
    """Hashed suppression list of domains that opted out of merchant outreach."""

    __tablename__ = "outreach_suppressions"

    domain_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
