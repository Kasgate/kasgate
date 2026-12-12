import ipaddress
import math
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import unquote, urlsplit

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.bip340 import public_key_from_secret

KaspaNetwork = Literal["kaspa:testnet-10", "kaspa:mainnet"]

SOMPI_PER_KAS: int = 100_000_000
PLATFORM_FEE_BPS: int = 150
BPS_DENOMINATOR: int = 10_000
X402_VERSION: int = 2
X402_SCHEME: str = "kaspa-exact-v1"
X402_ASSET: str = "KAS"
DEFAULT_MIN_OUTPUT_SOMPI: int = 20_000_000
# Default platform-fee floor in sompi (0.2 KAS): PLATFORM_FEE_MIN_SOMPI. PLATFORM_FEE_BPS above is the default rate
# and the contract floor that the 402 on-chain verifier (kaspa_engine.minimum_fee_sompi) still enforces.
PLATFORM_FEE_MIN_SOMPI: int = 20_000_000
PLATFORM_FEE_BPS_MAX: int = 1_000

# mainnet_strict: substrings that mark a testnet-10 node URL (case-insensitive).
TN10_RPC_INDICATORS: tuple[str, ...] = ("testnet", "electron-10", ":16210", ":17210")
# mainnet_strict: DATABASE_URL / REDIS_URL passwords that are template placeholders or well-known dev defaults.
PLACEHOLDER_PASSWORD_MARKERS: tuple[str, ...] = (
    "change-me",
    "change_me",
    "changeme",
    "replace-me",
    "replace_me",
    "placeholder",
    "your-password",
    "your_password",
)
PLACEHOLDER_PASSWORDS: frozenset[str] = frozenset(
    {"password", "postgres", "kasgate", "redis", "secret", "admin", "root", "test", "dev", "example"}
)
# mainnet_strict: an enabled setting whose name contains one of these is a testnet-only feature (flag or key).
TESTNET_ONLY_FLAG_MARKERS: tuple[str, ...] = ("faucet", "demo", "sandbox", "mock")

NETWORK_ADDRESS_PREFIX: dict[str, str] = {
    "kaspa:testnet-10": "kaspatest",
    "kaspa:mainnet": "kaspa",
}


class PreviousReceiptKey(BaseModel):
    """A retired receipt-signing public key that verifiers still accept until `valid_until` (kasgate-receipt-v1)."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    pubkey: str = Field(pattern=r"^[0-9a-f]{64}$")
    valid_from: datetime
    valid_until: datetime


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    kaspa_network: KaspaNetwork = "kaspa:testnet-10"
    kaspa_rpc_url: str | None = None
    kaspa_connect_timeout_seconds: float = Field(default=6.0, gt=0, le=120)
    kaspa_rpc_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    kasgate_treasury_address: str
    min_output_sompi: int = Field(default=DEFAULT_MIN_OUTPUT_SOMPI, ge=1)
    # Platform fee shared by the 402 proxy and KasGate Pay: max(ceil(gross * PLATFORM_FEE_BPS / 10_000),
    # PLATFORM_FEE_MIN_SOMPI). Defaults (150 bps, 0.2 KAS) are the live testnet-10 contract values.
    platform_fee_bps: int = Field(default=PLATFORM_FEE_BPS, ge=0, le=PLATFORM_FEE_BPS_MAX)
    platform_fee_min_sompi: int = Field(default=PLATFORM_FEE_MIN_SOMPI, ge=0)
    encryption_key: str = Field(min_length=44, max_length=44)
    database_url: str
    redis_url: str
    public_base_url: str = "http://localhost:8000"
    # Loopback port of this gateway's own listener (the Dockerfile serves on 8000): where a paid-feed endpoint whose
    # upstream_url is this gateway's own public origin + /internal/feeds/* is called instead of the public hairpin.
    self_feed_port: int = Field(default=8000, ge=1, le=65535)
    # N6 (SSRF to the gateway itself): a merchant upstream may not target the gateway's own public origin, hostnames
    # or IPs, nor any internal /_* path ON them (/_kasrelay/, /_gatekeeper/, /_demo-seller/, ...; loopback too; external
    # third-party upstreams may use paths such as /_search). The clean self-feed URL
    # (PUBLIC_BASE_URL + /internal/feeds/...) stays allowed. Merchants listed in UPSTREAM_ADMIN_MERCHANT_IDS are the
    # explicitly admin-flagged platform accounts (GateKeeper, demo seller, KasRelay) that may.
    kasgate_public_origin: str | None = None
    gateway_public_hostnames: list[str] = ["gw-kasgate.dagvault.io", "kasgate.dagvault.io"]
    gateway_public_ips: list[str] = []
    upstream_admin_merchant_ids: list[uuid.UUID] = []
    cors_origins: list[str] = ["http://localhost:3000"]
    payment_max_age_seconds: int = Field(default=120, ge=10, le=3600)
    settlement_mode: Literal["accepted", "mempool"] = "accepted"
    settlement_timeout_seconds: float = Field(default=8.0, gt=0, le=60)
    redelivery_window_seconds: int = Field(default=600, ge=0, le=3600)
    redelivery_max_attempts: int = Field(default=3, ge=0, le=10)
    session_ttl_seconds: int = Field(default=604_800, ge=300)
    kas_usd_price_url: str = "https://api.coingecko.com/api/v3/simple/price?ids=kaspa&vs_currencies=usd"
    oracle_cache_ttl_seconds: int = Field(default=60, ge=1, le=3600)
    oracle_max_staleness_seconds: int = Field(default=300, ge=1, le=86_400)
    oracle_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    oracle_min_sources: int = Field(default=2, ge=1, le=8)
    oracle_outlier_max_deviation: Decimal = Field(default=Decimal("0.5"), gt=0, le=10)
    oracle_source_coingecko: str = "https://api.coingecko.com/api/v3/simple/price?ids=kaspa&vs_currencies=usd"
    oracle_source_coinpaprika: str = "https://api.coinpaprika.com/v1/tickers/kas-kaspa"
    oracle_source_kraken: str = "https://api.kraken.com/0/public/Ticker?pair=KASUSD"
    oracle_source_mexc: str = "https://api.mexc.com/api/v3/ticker/price?symbol=KASUSDT"
    rate_limit_enabled: bool = True
    rate_limit_fail_closed: bool = True
    rl_merchant_create_per_hour: int = Field(default=5, ge=1)
    rl_auth_challenge_per_minute: int = Field(default=10, ge=1)
    rl_auth_verify_per_minute: int = Field(default=10, ge=1)
    rl_unpaid_proxy_per_minute: int = Field(default=300, ge=1)
    rl_receipt_lookup_per_minute: int = Field(default=120, ge=1)
    # CONTRACT v2.11: cap on one buyer's prepaid balance at one merchant (checked when a deposit is quoted).
    prepaid_max_balance_sompi: int = Field(default=10_000_000_000_000, ge=60_000_000, le=999_999_999_999_999_999)
    # CONTRACT v2.12: free trial calls consumed per client IP per hour (on top of the per-endpoint daily cap).
    rl_trial_calls_per_ip_per_hour: int = Field(default=30, ge=1)
    # CONTRACT v2.12 merchant webhooks: the outbox dispatcher and its retry schedule.
    webhook_dispatcher_enabled: bool = True
    webhook_poll_interval_seconds: float = Field(default=2.0, gt=0, le=60)
    webhook_batch_size: int = Field(default=20, ge=1, le=500)
    webhook_concurrency: int = Field(default=8, ge=1, le=64)
    webhook_timeout_seconds: float = Field(default=10.0, gt=0, le=30)
    webhook_max_attempts: int = Field(default=8, ge=1, le=20)
    webhook_backoff_base_seconds: float = Field(default=30.0, gt=0, le=3600)
    webhook_backoff_max_seconds: float = Field(default=3600.0, gt=0, le=86_400)
    webhook_lease_seconds: int = Field(default=60, ge=15, le=600)
    webhook_max_per_merchant: int = Field(default=10, ge=1, le=100)
    # POST /v1/webhooks/{id}/test per merchant per minute, and how many settled test events are kept per webhook.
    rl_webhook_test_per_minute: int = Field(default=10, ge=1)
    webhook_test_events_kept: int = Field(default=20, ge=1, le=1000)
    # rotate-secret: how long the previous secret keeps signing deliveries alongside the new one.
    webhook_secret_overlap_seconds: int = Field(default=86_400, ge=0, le=7 * 86_400)
    # CONTRACT v2.13 prepaid ledger worker: credit expiry and re-checks of submitted refund payouts.
    ledger_worker_enabled: bool = True
    ledger_poll_interval_seconds: float = Field(default=30.0, gt=0, le=3600)
    ledger_batch_size: int = Field(default=100, ge=1, le=1000)
    # A submitted refund payout that the node still cannot see after this long goes back to `requested` (its
    # tx_id stays on record and is still re-checked until `prepaid_payout_attempt_max_seconds`).
    prepaid_payout_pending_max_seconds: int = Field(default=86_400, ge=60, le=2_592_000)
    # Total time one upstream call may take (connect, response and body) before it counts as a timeout.
    upstream_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    # SHA-256 of a fully buffered proxied 2xx /p/{slug} body, sent as X-KasGate-Response-Hash.
    response_hash_enabled: bool = True
    # kasgate-channels-v1: covenant payment channels. testnet-10 only; enabling it elsewhere refuses to start.
    channels_enabled: bool = False
    # kasgate-reputation-v1: the recompute job rebuilds seller_reputation on this interval (default 15 minutes).
    reputation_job_enabled: bool = True
    reputation_interval_seconds: float = Field(default=900.0, gt=0, le=86_400)
    # kasrelay-v1: the node_health job probes listed kaspa-node endpoints on this interval.
    node_health_job_enabled: bool = True
    node_health_interval_seconds: float = Field(default=60.0, gt=0, le=3_600)
    # Orphaned in-flight prepaid debits: a debit whose upstream call never recorded a status (the worker died between
    # the debit and the response) is refunded by this sweeper once it is older than the age below. The age must stay
    # well above one upstream attempt, so a live request is never refunded under its own feet (see the validator).
    prepaid_debit_sweeper_enabled: bool = True
    prepaid_debit_sweeper_interval_seconds: float = Field(default=60.0, gt=0, le=3600)
    prepaid_debit_orphan_age_seconds: int = Field(default=900, ge=300, le=86_400)
    prepaid_debit_sweeper_batch_size: int = Field(default=100, ge=1, le=1000)
    # Failed-delivery auto-credit (run by the ledger worker): a paid call whose last delivery failed is credited once
    # its redelivery window, one full upstream attempt (UPSTREAM_TIMEOUT_SECONDS, rounded up) and this extra margin
    # have passed, so a redelivery claimed just before the window closed has finished first.
    failed_delivery_credit_grace_seconds: int = Field(default=30, ge=1, le=3600)
    # How far back the sweeper looks for uncredited failed deliveries (bounds each pass).
    failed_delivery_credit_lookback_seconds: int = Field(default=604_800, ge=3600, le=7_776_000)
    # An attempted payout tx_id the node has never confirmed is given up (`abandoned`) after this long.
    prepaid_payout_attempt_max_seconds: int = Field(default=604_800, ge=3600, le=31_536_000)
    # Re-check backoff after a transient node error on an attempted payout: base * 2^errors, capped.
    prepaid_payout_backoff_base_seconds: float = Field(default=30.0, gt=0, le=3600)
    prepaid_payout_backoff_max_seconds: float = Field(default=1800.0, gt=0, le=86_400)
    # A merchant's claim (`paying`) blocks the buyer's cancel for this long before a payout must be posted.
    prepaid_refund_claim_ttl_seconds: int = Field(default=900, ge=60, le=86_400)
    # Total time a refund can stay claimed, counted from its FIRST claim (`first_claimed_at`): no renewals past it.
    prepaid_refund_claim_max_seconds: int = Field(default=3600, ge=60, le=604_800)
    # After the buyer cancels a refund the merchant had claimed, its amount stays held this long before it becomes
    # spendable again (a payout broadcast just before the claim lapsed can still land and be recorded).
    prepaid_refund_cancel_cooldown_seconds: int = Field(default=1800, ge=0, le=604_800)
    # Pending (unconfirmed) payout attempts allowed per refund; more are refused with 409 `too_many_attempts`.
    prepaid_payout_max_pending_attempts: int = Field(default=3, ge=1, le=20)
    # Unseen attempts are re-checked after (attempt age x this fraction), capped by the backoff maximum.
    prepaid_payout_unseen_backoff_fraction: float = Field(default=0.1, gt=0, le=1)
    # POST /v1/prepaid/refunds/{id}/payout per merchant per minute.
    rl_refund_payout_per_merchant_per_minute: int = Field(default=20, ge=1)
    # Signed buyer refund/credit-status writes (POST /v1/prepaid/refunds, /cancel, /status, /credits/status)
    # per client IP per minute.
    rl_prepaid_refund_per_minute: int = Field(default=30, ge=1)
    # Reverse proxies (IPs or CIDRs, JSON list) whose X-Forwarded-For is trusted for the client IP used by rate
    # limits. Empty (default): X-Forwarded-For is ignored and the TCP peer address is the client.
    trusted_proxy_ips: list[str] = []
    # Testnet faucet (POST /v1/faucet/claim). Disabled unless FAUCET_PRIVATE_KEY (64 hex chars) is set; a dedicated hot
    # wallet key, never a buyer, treasury or merchant key. Enabling it on any network but testnet-10 refuses to start.
    faucet_private_key: SecretStr | None = None
    faucet_amount_sompi: int = Field(default=5_000_000_000, ge=1, le=1_000_000_000_000)
    faucet_daily_cap_sompi: int = Field(default=500_000_000_000, ge=1)
    faucet_max_network_fee_sompi: int = Field(default=10_000_000, ge=1)

    @field_validator("faucet_private_key")
    @classmethod
    def _faucet_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        raw = v.get_secret_value().strip().lower()
        if len(raw) != 64 or any(ch not in "0123456789abcdef" for ch in raw):
            raise ValueError("FAUCET_PRIVATE_KEY must be 64 hex characters")
        return SecretStr(raw)

    # kasgate-receipt-v1 (docs/CONTRACTS.md): BIP-340 key (64 hex chars) that signs delivery receipts. Unset = no
    # receipts are issued, GET /v1/receipts/{txid} answers 404 and no receipt_signing_pubkey is published. Testnet
    # only until Kyle approves a mainnet key; never a treasury, fee, merchant or buyer key.
    receipt_signing_key: SecretStr | None = None
    receipt_signing_key_valid_from: datetime = datetime(2026, 12, 3, tzinfo=UTC)
    # Retired public keys (JSON list of {pubkey, valid_from, valid_until}) published for 7 days after rotation.
    receipt_previous_keys: list[PreviousReceiptKey] = []

    @field_validator("receipt_signing_key")
    @classmethod
    def _receipt_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        raw = v.get_secret_value().strip().lower()
        if len(raw) != 64 or any(ch not in "0123456789abcdef" for ch in raw):
            raise ValueError("RECEIPT_SIGNING_KEY must be 64 hex characters")
        try:
            public_key_from_secret(bytes.fromhex(raw))
        except ValueError:
            raise ValueError("RECEIPT_SIGNING_KEY is not a valid BIP-340 secret") from None
        return SecretStr(raw)

    @model_validator(mode="after")
    def _receipt_testnet_only(self) -> "Settings":
        if self.receipt_signing_key is not None and self.kaspa_network != "kaspa:testnet-10":
            raise ValueError("RECEIPT_SIGNING_KEY is testnet only until a mainnet key is approved")
        return self

    # Shared secret for the internal paid-feed upstreams (GET /internal/feeds/*). KasGate injects it as the feed
    # endpoint's upstream header, so the feeds are reachable only through the paid proxy. Unset = feeds return 404.
    feed_secret: SecretStr | None = None

    @field_validator("feed_secret")
    @classmethod
    def _feed_secret(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        raw = v.get_secret_value().strip()
        if len(raw) < 32:
            raise ValueError("FEED_SECRET must be at least 32 characters")
        return SecretStr(raw)

    @property
    def faucet_enabled(self) -> bool:
        return self.faucet_private_key is not None

    @field_validator("trusted_proxy_ips")
    @classmethod
    def _proxies(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for item in v:
            try:
                out.append(str(ipaddress.ip_network(item.strip(), strict=False)))
            except ValueError as exc:
                raise ValueError(f"TRUSTED_PROXY_IPS entry {item!r} is not an IP address or CIDR") from exc
        return out

    @property
    def trusted_proxy_networks(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        return tuple(ipaddress.ip_network(item) for item in self.trusted_proxy_ips)

    @property
    def address_prefix(self) -> str:
        return NETWORK_ADDRESS_PREFIX[self.kaspa_network]

    @property
    def failed_delivery_credit_wait_seconds(self) -> int:
        """Seconds after the redelivery window before the sweep may credit: one upstream attempt plus the grace."""
        return math.ceil(self.upstream_timeout_seconds) + self.failed_delivery_credit_grace_seconds

    @model_validator(mode="after")
    def _orphan_age_exceeds_upstream_timeout(self) -> "Settings":
        floor = 3 * self.upstream_timeout_seconds + 60
        if self.prepaid_debit_orphan_age_seconds < floor:
            raise ValueError(
                f"PREPAID_DEBIT_ORPHAN_AGE_SECONDS must be at least 3 x UPSTREAM_TIMEOUT_SECONDS + 60 ({floor:g})"
            )
        return self

    @model_validator(mode="after")
    def _channels_testnet_only(self) -> "Settings":
        if self.channels_enabled and self.kaspa_network != "kaspa:testnet-10":
            raise ValueError("CHANNELS_ENABLED is testnet-10 only: it requires KASPA_NETWORK=kaspa:testnet-10")
        return self

    @model_validator(mode="after")
    def _faucet_testnet_only(self) -> "Settings":
        if self.faucet_private_key is not None and self.kaspa_network != "kaspa:testnet-10":
            raise ValueError("the faucet is testnet only: FAUCET_PRIVATE_KEY requires KASPA_NETWORK=kaspa:testnet-10")
        return self

    @model_validator(mode="after")
    def _treasury_matches_network(self) -> "Settings":
        if not self.kasgate_treasury_address.startswith(f"{self.address_prefix}:"):
            raise ValueError(
                f"KASGATE_TREASURY_ADDRESS must start with '{self.address_prefix}:' on {self.kaspa_network}"
            )
        from kaspa import Address

        if not Address.validate(self.kasgate_treasury_address):
            raise ValueError("KASGATE_TREASURY_ADDRESS is not a valid Kaspa address (bad checksum or placeholder)")
        if self.kaspa_network == "kaspa:mainnet" and not self.public_base_url.startswith("https://"):
            raise ValueError("PUBLIC_BASE_URL must use https:// on kaspa:mainnet")
        if self.public_base_url.endswith("/"):
            self.public_base_url = self.public_base_url.rstrip("/")
        default_coingecko = "https://api.coingecko.com/api/v3/simple/price?ids=kaspa&vs_currencies=usd"
        if self.kas_usd_price_url != default_coingecko and self.oracle_source_coingecko == default_coingecko:
            self.oracle_source_coingecko = self.kas_usd_price_url
        return self

    @model_validator(mode="after")
    def _platform_fee_supported(self) -> "Settings":
        if self.platform_fee_bps < PLATFORM_FEE_BPS:
            raise ValueError(
                f"PLATFORM_FEE_BPS below {PLATFORM_FEE_BPS} is not supported yet: the 402 on-chain verifier "
                f"(kaspa_engine.minimum_fee_sompi) still enforces the {PLATFORM_FEE_BPS} bps contract floor, so a "
                "lower rate would reject every k402 payment"
            )
        return self

    @model_validator(mode="after")
    def _mainnet_strict(self) -> "Settings":
        """kaspa:mainnet fails closed at startup on any testnet leftover, placeholder secret or testnet-only flag."""
        if self.kaspa_network != "kaspa:mainnet":
            return self
        problems = mainnet_strict_problems(self)
        if problems:
            raise ValueError("mainnet_strict: refusing to start on kaspa:mainnet: " + "; ".join(problems))
        return self


def _strings(value: object) -> list[str]:
    if isinstance(value, SecretStr):
        return [value.get_secret_value()]
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set, frozenset)):
        return [text for item in value for text in _strings(item)]
    if isinstance(value, BaseModel):
        return [text for item in value.model_dump().values() for text in _strings(item)]
    if value is None or isinstance(value, (bool, int, float, Decimal, datetime)):
        return []
    return [str(value)]


def _placeholder_password(url: str) -> bool:
    lowered = url.lower()
    if any(marker in lowered for marker in PLACEHOLDER_PASSWORD_MARKERS):
        return True
    try:
        password = urlsplit(url).password
    except ValueError:
        return True
    if password is None:
        return False
    password = unquote(password).strip().lower()
    return not password or password in PLACEHOLDER_PASSWORDS


def _flag_enabled(value: object) -> bool:
    """A bool flag that is on, or a key/secret that is set. Amounts and caps are inert on their own."""
    if isinstance(value, bool):
        return value
    if isinstance(value, SecretStr):
        return bool(value.get_secret_value().strip())
    return False


def mainnet_strict_problems(settings: "Settings") -> list[str]:
    """Every reason these settings may not run on kaspa:mainnet (empty = clean). Pure; used by _mainnet_strict."""
    problems: list[str] = []
    fields = type(settings).model_fields
    for name in fields:
        if any("kaspatest:" in text.lower() for text in _strings(getattr(settings, name))):
            problems.append(f"{name.upper()} contains a kaspatest: (testnet) address")
    for name in ("database_url", "redis_url"):
        if _placeholder_password(getattr(settings, name)):
            problems.append(f"{name.upper()} uses a placeholder or default password")
    try:
        Fernet(settings.encryption_key.encode("ascii"))
    except (ValueError, UnicodeEncodeError, TypeError):
        problems.append("ENCRYPTION_KEY is not a valid Fernet key (32 url-safe base64-encoded bytes)")
    rpc_url = (settings.kaspa_rpc_url or "").lower()
    hits = [marker for marker in TN10_RPC_INDICATORS if marker in rpc_url]
    if hits:
        problems.append(f"KASPA_RPC_URL points at a testnet-10 node ({', '.join(hits)})")
    for name in fields:
        if any(marker in name for marker in TESTNET_ONLY_FLAG_MARKERS) and _flag_enabled(getattr(settings, name)):
            problems.append(f"{name.upper()} enables a testnet-only faucet/demo/sandbox feature")
    if settings.channels_enabled:
        problems.append("CHANNELS_ENABLED is testnet-10 only")
    return problems


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
