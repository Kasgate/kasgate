"""Environment-driven settings for GateKeeper (testnet-10 only, fail-closed)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from kaspa import Address
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

TN10_NETWORK: Literal["kaspa:testnet-10"] = "kaspa:testnet-10"
TN10_ADDRESS_PREFIX = "kaspatest:"
DEFAULT_KASPA_REST_URL = "https://api-tn10.kaspa.org"
DEFAULT_MAX_PER_CALL_SOMPI = 100_000_000  # 1.0 KAS
DEFAULT_MAX_DAILY_SOMPI = 1_000_000_000  # 10.0 KAS
SOMPI_PER_KAS = 100_000_000
MAX_SQLITE_INT = (1 << 63) - 1

ALLOWED_TN10_REST_HOSTS = frozenset({"api-tn10.kaspa.org"})
_LOCAL_REST_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

_KASPATEST_RE = re.compile(r"^kaspatest:[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$")
_TX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_PRIVATE_KEY_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class ConfigError(ValueError):
    """Raised when GateKeeper configuration violates testnet-10 safety invariants."""


def validate_tn10_address(value: str) -> str:
    """Strictly validate a lowercase Kaspa testnet-10 address (`kaspatest:` + valid checksum)."""
    if not isinstance(value, str):
        raise ConfigError("address must be a string")
    if value != value.strip() or value != value.lower():
        raise ConfigError("address must be lowercase without leading or trailing whitespace")
    if value.startswith("kaspa:"):
        raise ConfigError("mainnet 'kaspa:' addresses are forbidden; GateKeeper is testnet-10 only")
    if not value.startswith(TN10_ADDRESS_PREFIX):
        raise ConfigError(f"address must start with '{TN10_ADDRESS_PREFIX}'")
    if not _KASPATEST_RE.fullmatch(value):
        raise ConfigError("malformed Kaspa testnet-10 address")
    if not Address.validate(value):
        raise ConfigError("invalid Kaspa testnet-10 address checksum")
    return value


def validate_tx_id(value: str) -> str:
    """Strictly validate a 64-character lowercase hexadecimal transaction ID."""
    if not isinstance(value, str):
        raise ConfigError("tx_id must be a string")
    if value != value.strip() or value != value.lower():
        raise ConfigError("tx_id must be lowercase hexadecimal without leading or trailing whitespace")
    if not _TX_ID_RE.fullmatch(value):
        raise ConfigError("tx_id must be 64 lowercase hexadecimal characters")
    return value


def validate_private_key_hex(value: str) -> str:
    """Validate a 32-byte (64-hex) secp256k1 private key without echoing it in errors."""
    if not isinstance(value, str):
        raise ConfigError("wallet private key must be a string")
    if value != value.strip() or value != value.lower():
        raise ConfigError("wallet private key must be lowercase hexadecimal without whitespace")
    if not _PRIVATE_KEY_HEX_RE.fullmatch(value):
        raise ConfigError("wallet private key must be 64 lowercase hexadecimal characters")
    if value == "0" * 64:
        raise ConfigError("wallet private key cannot be all zeros")
    return value


def validate_kaspa_rest_url(value: str, *, allow_local: bool = False) -> str:
    """Validate `KASPA_REST_URL` against an explicit TN10 host allowlist (fail-closed)."""
    if not isinstance(value, str):
        raise ConfigError("KASPA_REST_URL must be a string")
    if value != value.strip():
        raise ConfigError("KASPA_REST_URL must not contain leading or trailing whitespace")
    cleaned = value.rstrip("/")
    parsed = urlparse(cleaned)

    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError("KASPA_REST_URL must be an http:// or https:// URL")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError("KASPA_REST_URL must not contain embedded credentials")
    if parsed.query or parsed.fragment:
        raise ConfigError("KASPA_REST_URL must not contain query parameters or fragments")

    raw_host = parsed.hostname
    if not raw_host:
        raise ConfigError("KASPA_REST_URL must include a hostname")
    if not raw_host.isascii() or raw_host.endswith("."):
        raise ConfigError("KASPA_REST_URL hostname must be canonical ASCII without a trailing dot")

    host = raw_host.lower()
    if host in ALLOWED_TN10_REST_HOSTS:
        if parsed.scheme != "https":
            raise ConfigError("remote TN10 REST endpoint must use https://")
        return cleaned

    if allow_local and host in _LOCAL_REST_HOSTS:
        return cleaned

    raise ConfigError(
        "KASPA_REST_URL host is not in the testnet-10 allowlist; "
        f"allowed remote hosts: {sorted(ALLOWED_TN10_REST_HOSTS)}"
    )


class GateKeeperSettings(BaseSettings):
    """Strict, fail-closed settings for GateKeeper on Kaspa testnet-10."""

    model_config = SettingsConfigDict(
        env_prefix="",
        extra="forbid",
        case_sensitive=False,
        validate_default=True,
        hide_input_in_errors=True,
    )

    kaspa_network: str = Field(default=TN10_NETWORK, alias="KASPA_NETWORK")
    kaspa_rest_url: str = Field(default=DEFAULT_KASPA_REST_URL, alias="KASPA_REST_URL")
    allow_local_rest_url: bool = Field(default=False, alias="GATEKEEPER_ALLOW_LOCAL_REST_URL")
    gatekeeper_data_dir: Path = Field(default=Path("data/gatekeeper"), alias="GATEKEEPER_DATA_DIR")
    policy_path: Path | None = Field(default=None, alias="GATEKEEPER_POLICY_PATH")
    v2_db_path: Path | None = Field(default=None, alias="GATEKEEPER_V2_DB_PATH")

    wallet_private_key: SecretStr | None = Field(default=None, alias="GATEKEEPER_WALLET_PRIVATE_KEY")
    wallet_address: str | None = Field(default=None, alias="GATEKEEPER_WALLET_ADDRESS")

    max_per_call_sompi: int = Field(
        default=DEFAULT_MAX_PER_CALL_SOMPI,
        gt=0,
        le=MAX_SQLITE_INT,
        alias="GATEKEEPER_MAX_PER_CALL_SOMPI",
    )
    max_daily_sompi: int = Field(
        default=DEFAULT_MAX_DAILY_SOMPI,
        gt=0,
        le=MAX_SQLITE_INT,
        alias="GATEKEEPER_MAX_DAILY_SOMPI",
    )

    http_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0, alias="GATEKEEPER_HTTP_TIMEOUT_SECONDS")
    http_max_retries: int = Field(default=2, ge=0, le=5, alias="GATEKEEPER_HTTP_MAX_RETRIES")

    @field_validator("kaspa_network")
    @classmethod
    def _require_tn10_network(cls, value: str) -> str:
        if value != value.strip() or value != value.lower() or value != TN10_NETWORK:
            raise ConfigError(f"unsupported network; GateKeeper only permits '{TN10_NETWORK}'")
        return value

    @field_validator("wallet_address")
    @classmethod
    def _validate_wallet_address(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return None
        return validate_tn10_address(value)

    @field_validator("wallet_private_key")
    @classmethod
    def _validate_wallet_private_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if raw == "":
            return None
        return SecretStr(validate_private_key_hex(raw))

    @field_validator("http_timeout_seconds")
    @classmethod
    def _validate_timeout(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ConfigError("http_timeout_seconds must be finite")
        return value

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> GateKeeperSettings:
        self.kaspa_rest_url = validate_kaspa_rest_url(
            self.kaspa_rest_url,
            allow_local=self.allow_local_rest_url,
        )
        if self.max_per_call_sompi > self.max_daily_sompi:
            raise ConfigError("max_per_call_sompi cannot exceed max_daily_sompi")
        return self


def load_settings() -> GateKeeperSettings:
    """Load and validate GateKeeper settings from environment variables (fail-closed)."""
    return GateKeeperSettings()
