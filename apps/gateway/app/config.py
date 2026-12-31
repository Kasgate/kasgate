import base64
import ipaddress
import math
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.bip340 import public_key_from_secret

KaspaNetwork = Literal["kaspa:testnet-10", "kaspa:mainnet"]

SOMPI_PER_KAS: int = 100_000_000
PLATFORM_FEE_BPS: int = 150
"""Compatibility default (1.5%) for the generic fee helper. HTTP 402 charges 1% with a 0.2 KAS minimum (app.fees).

KasGate Pay uses PAY_FEE_BPS_DEFAULT.
"""
BPS_DENOMINATOR: int = 10_000
X402_VERSION: int = 2
X402_SCHEME: str = "kaspa-exact-v1"
X402_ASSET: str = "KAS"
DEFAULT_MIN_OUTPUT_SOMPI: int = 20_000_000
# KasGate Pay platform-fee defaults (PLATFORM_FEE_BPS / PLATFORM_FEE_MIN_SOMPI env): 75 bps (0.75 %) and 0.2 KAS.
# PLATFORM_FEE_BPS=0 is the testnet-10 launch tier (zero fee, no fee output). They configure KasGate Pay ONLY: the 402
# proxy rate on every network is 100 bps (1%, rounded up to a whole sompi), with a 0.2 KAS minimum (app.fees).
# KasRelay endpoints keep 150 bps (1.5%), with the same minimum.
PAY_FEE_BPS_DEFAULT: int = 75
PLATFORM_FEE_MIN_SOMPI: int = 20_000_000
PLATFORM_FEE_BPS_MAX: int = 1_000
PLATFORM_FEE_MIN_SOMPI_MAX: int = 10_000_000_000  # 100 KAS ceiling

# mainnet_strict: substrings that mark a testnet/devnet/simnet node URL (case-insensitive) ...
TN10_RPC_INDICATORS: tuple[str, ...] = ("testnet", "tn10", "tn11", "devnet", "simnet", "electron-10")
# ... and the testnet/devnet wRPC/gRPC/P2P ports (matched as whole ports, so :172100 is not :17210).
TESTNET_RPC_PORTS: tuple[str, ...] = ("16210", "16211", "17210", "17211", "17310", "18210", "18211")
# Pinned public wRPC failover: KASPA_RPC_FALLBACK_URLS holds at most this many fallbacks after KASPA_RPC_URL.
MAX_RPC_FALLBACK_URLS: int = 4
# Hostname suffixes treated as private (plaintext ws:// is allowed to them on mainnet, like single-label hostnames).
PRIVATE_HOST_SUFFIXES: tuple[str, ...] = (".internal", ".local", ".lan", ".localhost", ".home.arpa")
MAINNET_MIN_PASSWORD_LENGTH: int = 8
MIN_ENCRYPTION_KEY_DISTINCT_BYTES: int = 8
# mainnet_strict: hostnames that may never be the public hostnames of a mainnet gateway: documentation placeholders
# (and their subdomains) and the live testnet-10 deployment (the defaults of GATEWAY_PUBLIC_HOSTNAMES).
PLACEHOLDER_DOMAINS: tuple[str, ...] = ("example.com", "example.org", "example.invalid")
TN10_PUBLIC_HOSTNAMES: tuple[str, ...] = ("gw-kasgate.dagvault.io", "kasgate.dagvault.io")
LOCAL_ORIGIN_MARKERS: tuple[str, ...] = ("localhost", "127.0.0.1", "[::1]", "0.0.0.0")  # noqa: S104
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
    {"password", "postgres", "kasgate", "kasgate1", "redis", "secret", "admin", "root", "test", "dev", "example"}
)
PASSWORD_QUERY_KEYS: frozenset[str] = frozenset({"password", "passwd", "pwd", "pass"})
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
    # Kaspa REST indexer, used only to read the payload of an accepted MPP txid payment (default per network).
    kaspa_rest_url: str | None = None
    # Minimum DAA confirmation depth for Testnet 10 kUSDT (KCC-20) L1 settlement verification.
    kusdt_tn10_min_daa_depth: int = Field(default=10, ge=1)
    # Pinned failover: comma-separated wRPC Borsh URLs tried in order after KASPA_RPC_URL (empty = single node, as
    # before). At most MAX_RPC_FALLBACK_URLS; requires KASPA_RPC_URL. See KaspaEngine for failover and failback.
    kaspa_rpc_fallback_urls: str = ""
    # Independent multi-node confirmation before a Kaspa L1 payment is marked paid. Always on for kaspa:mainnet with two
    # or more pinned URLs; KASPA_RPC_REQUIRE_QUORUM=true turns it on anywhere (then at least KASPA_RPC_QUORUM_NODES
    # pinned URLs are required). KASPA_RPC_QUORUM_NODES counts the active node too (2 = one independent second node).
    kaspa_rpc_require_quorum: bool = False
    kaspa_rpc_quorum_nodes: int = Field(default=2, ge=2, le=1 + MAX_RPC_FALLBACK_URLS)
    kaspa_rpc_quorum_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    # Mainnet refuses to start with fewer pinned URLs than KASPA_RPC_QUORUM_NODES (never silently single-node), unless
    # this explicit opt-out is set (a single self-hosted mainnet node).
    kaspa_rpc_allow_single_node: bool = False
    # After a failover, the primary is re-probed at most this often; the gateway fails back only when it is healthy.
    kaspa_rpc_failback_seconds: float = Field(default=300.0, ge=5, le=86_400)
    # Per connect attempt budget for ONE node (no longer split across attempts).
    kaspa_connect_timeout_seconds: float = Field(default=4.0, gt=0, le=120)
    # Cap on one whole connect round over all pinned nodes.
    kaspa_connect_overall_timeout_seconds: float = Field(default=15.0, gt=0, le=300)
    kaspa_rpc_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    kasgate_treasury_address: str
    min_output_sompi: int = Field(default=DEFAULT_MIN_OUTPUT_SOMPI, ge=1)
    # KasGate Pay fee: max(ceil(gross * PLATFORM_FEE_BPS / 10_000), PLATFORM_FEE_MIN_SOMPI), capped at the gross, and
    # exactly 0 (no fee output) when PLATFORM_FEE_BPS=0 (the testnet-10 launch tier). Default 75 bps (0.75 %), 0.2 KAS.
    # These configure KasGate Pay ONLY; the 402 proxy rate is the negotiated fee version (app.fees).
    # PLATFORM_FEE_MIN_SOMPI must lie in [MIN_OUTPUT_SOMPI, 100 KAS].
    platform_fee_bps: int = Field(default=PAY_FEE_BPS_DEFAULT, ge=0, le=PLATFORM_FEE_BPS_MAX)
    platform_fee_min_sompi: int = Field(default=PLATFORM_FEE_MIN_SOMPI, ge=0)
    encryption_key: str = Field(min_length=44, max_length=44)
    database_url: str
    redis_url: str
    public_base_url: str = "http://localhost:8000"
    # Optional domain verification value served at GET /.well-known/402index-verify.txt (404 when empty).
    index402_verify_hash: str = ""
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
    # When False (e.g. testnet), /v1/catalog & /v1/directory are admin-approved only: public POST/PATCH/import
    # callers cannot self-set is_public_listed=True.
    allow_public_self_listing: bool = True
    # Anti-spam guardrails for permissionless public self-listing (POST/PATCH /v1/endpoints, OpenAPI import).
    # A seller needs at least this many settled payments before an endpoint of theirs may be listed publicly
    # (0 disables the gate). Admin-flagged platform merchants (UPSTREAM_ADMIN_MERCHANT_IDS) are exempt.
    public_listing_min_settled_payments: int = Field(default=1, ge=0)
    # At most this many active public listings per seller (0 disables the cap). Admin-flagged merchants are exempt.
    public_listing_max_per_seller: int = Field(default=5, ge=0)
    # Live reachability check of the upstream URL before an endpoint becomes (or stays, with a new URL) public.
    public_listing_health_check_enabled: bool = True
    public_listing_health_check_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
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
    rl_checkout_per_ip_per_minute: int = Field(default=300, ge=1)
    rl_checkout_per_route_per_minute: int = Field(default=6_000, ge=1)
    rl_proxy_per_ip_per_minute: int = Field(default=1_200, ge=1)
    rl_proxy_per_route_per_minute: int = Field(default=20_000, ge=1)
    load_shedding_enabled: bool = True
    checkout_max_inflight: int = Field(default=100, ge=1)
    proxy_max_inflight: int = Field(default=200, ge=1)
    load_shedding_retry_after_seconds: int = Field(default=1, ge=1)
    rl_receipt_lookup_per_minute: int = Field(default=120, ge=1)
    # Public buyer tax receipts (GET /v1/pay/receipts/{session_id} and its CSV), per client IP.
    rl_buyer_tax_receipt_per_minute: int = Field(default=60, ge=1)
    # CONTRACT v2.11: cap on one buyer's prepaid balance at one merchant (checked when a deposit is quoted).
    prepaid_max_balance_sompi: int = Field(default=10_000_000_000_000, ge=60_000_000, le=999_999_999_999_999_999)
    # CONTRACT v2.12: free trial calls consumed per client IP per hour (on top of the per-endpoint daily cap).
    rl_trial_calls_per_ip_per_hour: int = Field(default=30, ge=1)
    # Public directory "Run Free Trial" playground (POST /v1/directory/{slug}/playground-trial), fixed windows.
    playground_trial_per_ip_per_window: int = Field(default=20, ge=1)
    playground_trial_per_ip_slug_per_window: int = Field(default=3, ge=1)
    playground_trial_window_seconds: int = Field(default=600, ge=1, le=86400)
    playground_trial_timeout_seconds: float = Field(default=10.0, gt=0, le=10)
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
    # Real-time Kaspa L1 address webhooks
    l1_webhook_create_fee_sompi: int = Field(default=100_000_000, ge=1)
    l1_webhook_window_days: int = Field(default=30, ge=1, le=365)
    l1_webhook_deliveries_quota: int = Field(default=1000, ge=1, le=1_000_000)
    l1_webhook_max_active_per_merchant: int = Field(default=10, ge=1, le=100)
    l1_webhook_hourly_delivery_cap: int = Field(default=120, ge=1, le=10_000)
    l1_webhook_max_attempts: int = Field(default=5, ge=1, le=20)
    l1_webhook_disable_after_failures: int = Field(default=5, ge=1, le=100)
    l1_webhook_watcher_enabled: bool = False
    l1_webhook_poll_interval_seconds: float = Field(default=5.0, gt=0, le=300)
    l1_webhook_poll_batch_size: int = Field(default=50, ge=1, le=500)
    rl_l1_webhook_write_per_minute: int = Field(default=20, ge=1)
    rl_l1_webhook_test_per_minute: int = Field(default=10, ge=1)
    # Scoped agent budget keys
    agent_budget_max_active_per_merchant: int = Field(default=25, ge=1, le=500)
    rl_agent_budget_write_per_minute: int = Field(default=30, ge=1)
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
    # Mainnet Beta channel capacity cap: the largest funding output POST /v1/channels records, in sompi.
    # Default 5,000 KAS; 0 disables the cap. Over-cap opens are refused with 400 channel_capacity_exceeds_beta_cap.
    channel_beta_max_capacity_sompi: int = Field(default=500_000_000_000, ge=0, le=2**63 - 1)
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
    # Wave 4B stablecoin swap router (app/swap): non-custodial KAS -> USDC (Base) / USDT (TRC20) Pay settlement.
    # SWAP_ENABLED unset = on for testnet-10 (mock provider) and OFF on mainnet until explicitly enabled.
    # SWAP_PROVIDER_MODE: "mock" (deterministic TN10 provider, refused on mainnet) or "live" (ChangeNOW primary,
    # Changelly fallback; needs their API credentials). Partner commission is always 0%.
    swap_enabled: bool | None = None
    swap_provider_mode: Literal["mock", "live"] = "mock"
    changenow_api_key: SecretStr | None = None
    changenow_base_url: str = "https://api.changenow.io/v2"
    changelly_api_key: SecretStr | None = None
    # Changelly v2 RSA private key (PEM, or hex-encoded DER as Changelly issues it) that signs every request.
    changelly_api_secret: SecretStr | None = None
    changelly_base_url: str = "https://api.changelly.com/v2"
    swap_provider_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    swap_oracle_min_sources: int = Field(default=3, ge=1, le=4)
    swap_oracle_max_dispersion_bps: int = Field(default=100, ge=0, le=10_000)
    swap_oracle_max_age_seconds: int = Field(default=60, ge=1, le=3600)
    swap_max_spread_bps: int = Field(default=200, ge=0, le=10_000)
    # On-chain KasGate protocol fee for stablecoin swaps (bps of swap input). Default 0 keeps swap checkouts
    # single-output (compatible with 1-output wallets); Direct KAS Pay keeps PLATFORM_FEE_BPS=75 separately.
    swap_protocol_fee_bps: int = Field(default=0, ge=0, le=PLATFORM_FEE_BPS_MAX)
    swap_circuit_failure_threshold: int = Field(default=3, ge=1, le=100)
    swap_circuit_cooldown_seconds: int = Field(default=60, ge=1, le=86_400)
    # Confirmed Beta volume caps (USD, server-side, per UTC day for the daily ones).
    swap_beta_max_checkout_usd: Decimal = Field(default=Decimal("250"), gt=0)
    swap_beta_daily_merchant_cap_usd: Decimal = Field(default=Decimal("2500"), gt=0)
    swap_beta_daily_global_cap_usd: Decimal = Field(default=Decimal("10000"), gt=0)
    # Mock provider (testnet-10 only): its spread vs the gateway KAS/USD rate, in bps.
    swap_mock_spread_bps: int = Field(default=50, ge=0, le=1_000)

    # External invoice swaps (/v1/invoice-swaps): default on for testnet-10, default off on mainnet.
    invoice_swaps_enabled: bool | None = None
    invoice_swaps_kill_switch: bool = False
    invoice_swaps_sanctions_path: str | None = None
    invoice_swaps_sanctions_max_age_hours: int = Field(default=48, ge=1, le=168)
    invoice_swaps_blocked_countries: str = "CU,IR,KP,SY"

    @field_validator("changenow_api_key", "changelly_api_key", "changelly_api_secret")
    @classmethod
    def _swap_secret(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        return SecretStr(v.get_secret_value().strip())

    @property
    def swap_active(self) -> bool:
        """SWAP_ENABLED, defaulting to on for testnet-10 and off for every other network."""
        if self.swap_enabled is not None:
            return self.swap_enabled
        return self.kaspa_network == "kaspa:testnet-10"

    @property
    def invoice_swaps_active(self) -> bool:
        """INVOICE_SWAPS_ENABLED, defaulting to on for testnet-10 and off for every other network."""
        if self.invoice_swaps_enabled is not None:
            return self.invoice_swaps_enabled
        return self.kaspa_network == "kaspa:testnet-10"

    @property
    def changelly_configured(self) -> bool:
        return self.changelly_api_key is not None and self.changelly_api_secret is not None

    @model_validator(mode="after")
    def _swap_settings(self) -> "Settings":
        if not self.swap_active:
            return self
        if self.swap_provider_mode == "live" and self.changenow_api_key is None and not self.changelly_configured:
            raise ValueError(
                "SWAP_PROVIDER_MODE=live needs CHANGENOW_API_KEY and/or CHANGELLY_API_KEY + CHANGELLY_API_SECRET"
            )
        if (
            not self.swap_beta_max_checkout_usd
            <= self.swap_beta_daily_merchant_cap_usd
            <= (self.swap_beta_daily_global_cap_usd)
        ):
            raise ValueError(
                "swap Beta caps must satisfy SWAP_BETA_MAX_CHECKOUT_USD <= SWAP_BETA_DAILY_MERCHANT_CAP_USD <= "
                "SWAP_BETA_DAILY_GLOBAL_CAP_USD"
            )
        for name in ("changenow_base_url", "changelly_base_url"):
            if not getattr(self, name).startswith("https://"):
                raise ValueError(f"{name.upper()} must be an https:// URL")
        return self

    @field_validator("faucet_private_key")
    @classmethod
    def _faucet_key(cls, v: SecretStr | None) -> SecretStr | None:
        if v is None or not v.get_secret_value().strip():
            return None
        raw = v.get_secret_value().strip().lower()
        if len(raw) != 64 or any(ch not in "0123456789abcdef" for ch in raw):
            raise ValueError("FAUCET_PRIVATE_KEY must be 64 hex characters")
        return SecretStr(raw)

    # kasgate-receipt-v1 / v2 (docs/CONTRACTS.md): BIP-340 key (64 hex chars) that signs delivery receipts. Unset = no
    # receipts are issued, GET /v1/receipts/{txid} answers 404 and no receipt_signing_pubkey is published. Works on
    # testnet-10 as is; on kaspa:mainnet it needs RECEIPT_SIGNING_MAINNET_ENABLED=true (explicit opt-in). Never a
    # treasury, fee, merchant or buyer key.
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

    # Explicit opt-in for BIP-340 receipt signing on kaspa:mainnet. Default off: mainnet stays unsigned unless an
    # operator sets it together with RECEIPT_SIGNING_KEY.
    receipt_signing_mainnet_enabled: bool = False

    # Email OTP delivery via Resend and Testnet-only QA sink.
    resend_api_key: SecretStr | None = None
    email_from: str = "KasGate <no-reply@kasgate.app>"
    email_dev_sink_enabled: bool = False

    # WebAuthn / FIDO2 passkey relying party settings.
    webauthn_rp_id: str = ""
    webauthn_rp_name: str = "KasGate"
    webauthn_origins: str = ""

    # Rate limits for walletless onboarding & step-up re-authentication.
    rl_email_otp_request_per_ip_per_minute: int = Field(default=10, ge=1, le=1000)
    rl_email_otp_request_per_email_per_15m: int = Field(default=5, ge=1, le=100)
    rl_email_otp_verify_per_ip_per_minute: int = Field(default=20, ge=1, le=1000)
    rl_email_otp_verify_per_email_per_15m: int = Field(default=10, ge=1, le=100)
    rl_passkey_auth_per_minute: int = Field(default=20, ge=1, le=1000)
    rl_payout_update_per_merchant_per_hour: int = Field(default=10, ge=1, le=1000)
    rl_merchant_showcase_update_per_merchant_per_hour: int = Field(default=30, ge=1, le=1000)

    # Guided store setup (GateKeeper onboarding, Phase 1A). Off by default; mutating routes answer 404 when off.
    gatekeeper_onboarding_enabled: bool = False
    gatekeeper_onboarding_allow_mainnet: bool = False
    onboarding_support_email: str = "support@kasgate.app"
    rl_onboarding_write_per_merchant_per_minute: int = Field(default=30, ge=1, le=1000)
    rl_onboarding_recon_per_merchant_per_minute: int = Field(default=10, ge=1, le=1000)
    # Optional Shopify app credentials for the OAuth ownership proof (unset: only the meta tag proof works).
    shopify_onboarding_api_key: str | None = None
    shopify_onboarding_api_secret: SecretStr | None = None

    # Pricing abuse resistance: price-change cooldowns, spike detection, and receipt-backed disputes.
    price_change_cooldown_seconds: int = Field(default=600, ge=0, le=86400)
    price_spike_threshold_bps: int = Field(default=5000, ge=1, le=1_000_000)
    price_spike_max_hikes_in_cooldown: int = Field(default=1, ge=1, le=100)
    dispute_reputation_penalty: int = Field(default=10, ge=0, le=100)
    dispute_circuit_breaker_min_payers: int = Field(default=3, ge=1, le=1000)
    dispute_circuit_breaker_window_seconds: int = Field(default=86400, ge=60, le=2_592_000)
    dispute_circuit_breaker_duration_seconds: int = Field(default=3600, ge=60, le=604_800)

    @field_validator("resend_api_key", "shopify_onboarding_api_secret", mode="before")
    @classmethod
    def _empty_resend_key(cls, v: object) -> object:
        if isinstance(v, str) and not v.strip():
            return None
        return v

    @model_validator(mode="after")
    def _email_dev_sink_testnet_only(self) -> "Settings":
        if self.email_dev_sink_enabled and self.kaspa_network != "kaspa:testnet-10":
            raise ValueError("EMAIL_DEV_SINK_ENABLED=true is allowed on kaspa:testnet-10 only")
        return self

    @property
    def effective_webauthn_rp_id(self) -> str:
        raw = (self.webauthn_rp_id or "").strip()
        if raw:
            return raw
        return "testnet.kasgate.app" if self.kaspa_network == "kaspa:testnet-10" else "kasgate.app"

    @property
    def effective_webauthn_origins(self) -> list[str]:
        raw = (self.webauthn_origins or "").strip()
        if raw:
            return [part.strip().rstrip("/") for part in raw.split(",") if part.strip()]
        origins: list[str] = [f"https://{self.effective_webauthn_rp_id}"]
        for candidate in (self.kasgate_public_origin, self.public_base_url):
            cleaned = (candidate or "").strip().rstrip("/")
            if cleaned and cleaned not in origins:
                origins.append(cleaned)
        return origins

    @model_validator(mode="after")
    def _receipt_signing_network_gate(self) -> "Settings":
        if self.receipt_signing_mainnet_enabled and self.receipt_signing_key is None:
            raise ValueError(
                "RECEIPT_SIGNING_MAINNET_ENABLED=true requires RECEIPT_SIGNING_KEY: set the receipt signing key or "
                "unset RECEIPT_SIGNING_MAINNET_ENABLED"
            )
        if (
            self.receipt_signing_key is not None
            and self.kaspa_network != "kaspa:testnet-10"
            and not self.receipt_signing_mainnet_enabled
        ):
            raise ValueError(
                "RECEIPT_SIGNING_KEY on a network other than kaspa:testnet-10 requires "
                "RECEIPT_SIGNING_MAINNET_ENABLED=true (explicit mainnet opt-in)"
            )
        return self

    # KasGate Pay v2 Phase C: optional non-custodial fiat-to-KAS on-ramp widget configuration.
    # Unset = on-ramp disabled cleanly (POST /v1/pay/sessions/{id}/onramp returns enabled=false).
    kasgate_onramp_provider: str | None = None
    kasgate_onramp_widget_url: str | None = None

    @field_validator("kasgate_onramp_provider", "kasgate_onramp_widget_url")
    @classmethod
    def _strip_optional_onramp(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned if cleaned else None

    # Signed server error alerts. Empty URL disables alerts. Testnet sends only when a URL is explicitly set.
    kasgate_alert_webhook_url: str = Field(default="", repr=False)
    kasgate_alert_webhook_secret: SecretStr | None = None
    # Comma-separated merchant IDs excluded from error alerts, such as the internal demo store.
    kasgate_alert_ignore_merchant_ids: str = ""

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
    def rpc_fallback_urls(self) -> list[str]:
        """KASPA_RPC_FALLBACK_URLS split on commas, stripped, blanks dropped (in order)."""
        return [item.strip() for item in self.kaspa_rpc_fallback_urls.split(",") if item.strip()]

    @property
    def rpc_urls(self) -> list[str]:
        """Pinned wRPC URLs in failover order (primary first); empty = the public Resolver (testnet-10 only)."""
        primary = (self.kaspa_rpc_url or "").strip()
        return [primary, *self.rpc_fallback_urls] if primary else []

    @property
    def rpc_quorum_active(self) -> bool:
        """Payments need a second pinned node's confirmation: on mainnet (unless KASPA_RPC_ALLOW_SINGLE_NODE), or the
        explicit flag. Startup guarantees enough pinned URLs whenever this is True."""
        if self.kaspa_rpc_require_quorum:
            return True
        if self.kaspa_network != "kaspa:mainnet":
            return False
        # The single-node opt-out only matters when fewer nodes than the quorum are pinned.
        return not (self.kaspa_rpc_allow_single_node and len(self.rpc_urls) < self.kaspa_rpc_quorum_nodes)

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
    def _rpc_pinning(self) -> "Settings":
        """KASPA_RPC_FALLBACK_URLS / quorum shape, on every network (an empty fallback list changes nothing)."""
        fallbacks = self.rpc_fallback_urls
        if fallbacks and not (self.kaspa_rpc_url or "").strip():
            raise ValueError("KASPA_RPC_FALLBACK_URLS requires KASPA_RPC_URL (the primary pinned node)")
        if len(fallbacks) > MAX_RPC_FALLBACK_URLS:
            raise ValueError(
                f"KASPA_RPC_FALLBACK_URLS takes at most {MAX_RPC_FALLBACK_URLS} URLs, got {len(fallbacks)}"
            )
        primary = (self.kaspa_rpc_url or "").strip()
        if primary:
            try:
                primary_parts = urlsplit(primary)
                primary_ok = primary_parts.scheme.lower() in ("ws", "wss") and bool(primary_parts.hostname)
            except ValueError:
                primary_ok = False
            if not primary_ok:
                raise ValueError("KASPA_RPC_URL must be a ws:// or wss:// URL")
        for url in fallbacks:
            try:
                parts = urlsplit(url)
                ok = parts.scheme.lower() in ("ws", "wss") and bool(parts.hostname)
            except ValueError:
                ok = False
            if not ok:
                raise ValueError(f"KASPA_RPC_FALLBACK_URLS entry {redact_rpc_url(url)!r} is not a ws:// or wss:// URL")
        normalized = [normalize_rpc_url(url) for url in self.rpc_urls]
        if len(set(normalized)) != len(normalized):
            raise ValueError("KASPA_RPC_URL and KASPA_RPC_FALLBACK_URLS must all be different nodes")
        if self.kaspa_rpc_require_quorum and len(self.rpc_urls) < self.kaspa_rpc_quorum_nodes:
            raise ValueError(
                f"KASPA_RPC_REQUIRE_QUORUM needs at least KASPA_RPC_QUORUM_NODES={self.kaspa_rpc_quorum_nodes} pinned "
                f"URLs (KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS), got {len(self.rpc_urls)}"
            )
        if (
            self.kaspa_network == "kaspa:mainnet"
            and not self.kaspa_rpc_allow_single_node
            and len(self.rpc_urls) < self.kaspa_rpc_quorum_nodes
        ):
            raise ValueError(
                f"kaspa:mainnet needs at least KASPA_RPC_QUORUM_NODES={self.kaspa_rpc_quorum_nodes} pinned node URLs "
                f"(KASPA_RPC_URL + KASPA_RPC_FALLBACK_URLS) for 2-node payment confirmation, got {len(self.rpc_urls)}; "
                "set KASPA_RPC_ALLOW_SINGLE_NODE=true only for a single self-hosted mainnet node"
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
    def _platform_fee_min_bounded(self) -> "Settings":
        if not self.min_output_sompi <= self.platform_fee_min_sompi <= PLATFORM_FEE_MIN_SOMPI_MAX:
            raise ValueError(
                f"PLATFORM_FEE_MIN_SOMPI must be between MIN_OUTPUT_SOMPI ({self.min_output_sompi}, the KIP-9 output "
                f"floor) and {PLATFORM_FEE_MIN_SOMPI_MAX} sompi (100 KAS), got {self.platform_fee_min_sompi}"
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


def _weak_password_reason(url: str) -> str | None:
    """Why the password of a DATABASE_URL / REDIS_URL is unusable on mainnet (None = fine).

    Looks at the userinfo password and at `?password=`-style query parameters; a missing or empty password, a
    template placeholder (change-me*, ...), a well-known default (postgres, kasgate1, ...) and anything shorter than
    MAINNET_MIN_PASSWORD_LENGTH are all refused.
    """
    lowered = url.lower()
    if any(marker in lowered for marker in PLACEHOLDER_PASSWORD_MARKERS):
        return "a placeholder or default password"
    try:
        parts = urlsplit(url)
        passwords = [] if parts.password is None else [parts.password]
        query = parse_qs(parts.query, keep_blank_values=True)
    except ValueError:
        return "an unparseable URL"
    for key, values in query.items():
        if key.lower() in PASSWORD_QUERY_KEYS:
            passwords.extend(values)
    if not passwords or not any(item.strip() for item in passwords):
        return "no password"
    for raw in passwords:
        password = unquote(raw).strip().lower()
        if not password:
            return "an empty password"
        if password in PLACEHOLDER_PASSWORDS or any(marker in password for marker in PLACEHOLDER_PASSWORD_MARKERS):
            return "a placeholder or default password"
        if len(password) < MAINNET_MIN_PASSWORD_LENGTH:
            return f"a password shorter than {MAINNET_MIN_PASSWORD_LENGTH} characters"
    return None


def _url_host(value: str) -> str:
    candidate = value.strip().lower()
    try:
        host = urlsplit(candidate if "://" in candidate else f"//{candidate}").hostname
    except ValueError:
        host = None
    return host or candidate


def _is_placeholder_host(host: str) -> bool:
    return any(host == domain or host.endswith(f".{domain}") for domain in PLACEHOLDER_DOMAINS)


def _is_tn10_host(host: str) -> bool:
    return host in TN10_PUBLIC_HOSTNAMES


def _flag_enabled(value: object) -> bool:
    """A bool flag that is on, or a key/secret that is set. Amounts and caps are inert on their own."""
    if isinstance(value, bool):
        return value
    if isinstance(value, SecretStr):
        return bool(value.get_secret_value().strip())
    return False


def _encryption_key_problems(key: str) -> list[str]:
    try:
        Fernet(key.encode("ascii"))
        raw = base64.urlsafe_b64decode(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError, TypeError):
        return ["ENCRYPTION_KEY is not a valid Fernet key (32 url-safe base64-encoded bytes)"]
    if len(set(raw)) < MIN_ENCRYPTION_KEY_DISTINCT_BYTES:
        return ["ENCRYPTION_KEY is a degenerate low-entropy key; generate it with Fernet.generate_key()"]
    return []


def redact_rpc_url(url: str) -> str:
    """scheme://host[:port]/path of a node URL: never userinfo, query or fragment (safe for logs and /healthz)."""
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable url>"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme.lower()}://{host}{port}{parts.path}"


def normalize_rpc_url(url: str) -> str:
    """Canonical form of a node URL for duplicate detection: lowercase scheme and host, trailing dot of an FQDN
    removed, default port (:443 for wss, :80 for ws) removed, trailing slashes of the path removed."""
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port
    except ValueError:
        return url.strip().lower()
    if ":" in host:
        host = f"[{host}]"
    default = {"wss": 443, "ws": 80}.get(scheme)
    port_text = "" if port is None or port == default else f":{port}"
    return f"{scheme}://{host}{port_text}{parts.path.rstrip('/')}"


def _is_private_host(host: str) -> bool:
    """A host plaintext ws:// may reach on mainnet: a single-label name (a compose service), a private suffix, or a
    loopback / private / link-local IP. Everything else is a remote public host and must use wss://. Numeric, hex or
    octal single-label encodings of an IP (134744072, 0x08080808) count as remote."""
    host = host.strip().lower().rstrip(".")
    if not host:
        return False
    if host.isdigit() or re.fullmatch(r"0x[0-9a-f]+", host):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host == "localhost" or host.endswith(PRIVATE_HOST_SUFFIXES)
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _rpc_problems(rpc_url: str | None, name: str = "KASPA_RPC_URL") -> list[str]:
    url = (rpc_url or "").strip().lower()
    if not url:
        return ["KASPA_RPC_URL is empty: set the wRPC URL of your own synced mainnet node"]
    hits = [marker for marker in TN10_RPC_INDICATORS if marker in url]
    hits.extend(f":{port}" for port in TESTNET_RPC_PORTS if re.search(rf":{port}(?!\d)", url))
    if hits:
        return [f"{name} points at a testnet/devnet node ({', '.join(hits)})"]
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return [f"{name} is not a valid URL"]
    if parts.scheme not in ("ws", "wss"):
        return [f"{name} must be a ws:// (private hosts only) or wss:// URL"]
    if parts.scheme == "ws" and not _is_private_host(host):
        return [f"{name} uses plaintext ws:// to the remote host {host!r}: a public node must be pinned as wss://"]
    return []


def _public_surface_problems(settings: "Settings") -> list[str]:
    problems: list[str] = []
    for origin in settings.cors_origins:
        lowered = origin.strip().lower()
        if "*" in lowered or any(marker in lowered for marker in LOCAL_ORIGIN_MARKERS):
            problems.append(f"CORS_ORIGINS contains {origin!r} (wildcard or localhost origin)")
    hosts = {
        "GATEWAY_PUBLIC_HOSTNAMES": [_url_host(item) for item in settings.gateway_public_hostnames],
        "PUBLIC_BASE_URL": [_url_host(settings.public_base_url)],
        "KASGATE_PUBLIC_ORIGIN": [_url_host(settings.kasgate_public_origin)] if settings.kasgate_public_origin else [],
    }
    for name, values in hosts.items():
        for host in values:
            if _is_placeholder_host(host):
                problems.append(f"{name} contains the placeholder host {host!r}")
            elif _is_tn10_host(host):
                problems.append(f"{name} contains the testnet-10 host {host!r}")
    if any(host in LOCAL_ORIGIN_MARKERS for host in hosts["PUBLIC_BASE_URL"]):
        problems.append("PUBLIC_BASE_URL is a localhost URL")
    if not settings.gateway_public_hostnames:
        problems.append("GATEWAY_PUBLIC_HOSTNAMES is empty: set the own public hostnames of the mainnet gateway")
    if not settings.gateway_public_ips:
        problems.append(
            "GATEWAY_PUBLIC_IPS is empty: set the own public IPs (the own-IP SSRF guard is inert without them)"
        )
    return problems


def mainnet_strict_problems(settings: "Settings") -> list[str]:
    """Every reason these settings may not run on kaspa:mainnet (empty = clean). Pure; used by _mainnet_strict."""
    problems: list[str] = []
    fields = type(settings).model_fields
    for name in fields:
        if any("kaspatest:" in text.lower() for text in _strings(getattr(settings, name))):
            problems.append(f"{name.upper()} contains a kaspatest: (testnet) address")
    for name in ("database_url", "redis_url"):
        reason = _weak_password_reason(getattr(settings, name))
        if reason is not None:
            problems.append(f"{name.upper()} uses {reason}")
    problems.extend(_encryption_key_problems(settings.encryption_key))
    problems.extend(_rpc_problems(settings.kaspa_rpc_url))
    for url in settings.rpc_fallback_urls:
        problems.extend(_rpc_problems(url, "KASPA_RPC_FALLBACK_URLS"))
    problems.extend(_public_surface_problems(settings))
    for name in fields:
        if any(marker in name for marker in TESTNET_ONLY_FLAG_MARKERS) and _flag_enabled(getattr(settings, name)):
            problems.append(f"{name.upper()} enables a testnet-only faucet/demo/sandbox feature")
    if settings.channels_enabled:
        problems.append("CHANNELS_ENABLED is testnet-10 only")
    if settings.swap_active and settings.swap_provider_mode != "live":
        problems.append(
            "SWAP_PROVIDER_MODE=mock is testnet-10 only: a mainnet stablecoin swap must use SWAP_PROVIDER_MODE=live"
        )
    if settings.invoice_swaps_active and settings.swap_provider_mode != "live":
        problems.append(
            "SWAP_PROVIDER_MODE=mock is testnet-10 only: mainnet invoice swaps require SWAP_PROVIDER_MODE=live"
        )
    return problems


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
