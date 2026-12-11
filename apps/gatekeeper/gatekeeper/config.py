"""Environment-driven settings for GateKeeper (testnet-10 only, fail-closed)."""

from __future__ import annotations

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

_KASPATEST_RE = re.compile(r"^kaspatest:[qpzry9x8gf2tvdw0s3jn54khce6mua7l]{61,63}$")
_TX_ID_RE = re.compile(r"^[0-9a-f]{64}$")
_PRIVATE_KEY_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_MAINNET_API_HOSTS = frozenset({"api.kaspa.org"})


class ConfigError(ValueError):
    """Raised when GateKeeper configuration violates testnet-10 safety invariants."""


def validate_tn10_address(value: str) -> str:
    """Validate and normalize a Kaspa testnet-10 address (`kaspatest:` prefix + valid checksum)."""
    normalized = value.strip().lower()
    if normalized.startswith("kaspa:"):
        raise ConfigError("mainnet 'kaspa:' addresses are forbidden; GateKeeper is testnet-10 only")
    if not normalized.startswith(TN10_ADDRESS_PREFIX):
        raise ConfigError(f"address must start with '{TN10_ADDRESS_PREFIX}'")
    if not _KASPATEST_RE.fullmatch(normalized):
        raise ConfigError("malformed Kaspa testnet-10 address")
    if not Address.validate(normalized):
        raise ConfigError("invalid Kaspa testnet-10 address checksum")
    return normalized


def validate_tx_id(value: str) -> str:
    """Validate and normalize a 64-character lowercase hexadecimal transaction ID."""
    normalized = value.strip().lower()
    if not _TX_ID_RE.fullmatch(normalized):
        raise ConfigError("tx_id must be 64 hexadecimal characters")
    return normalized


def validate_private_key_hex(value: str) -> str:
    """Validate a 32-byte (64-hex) secp256k1 private key without echoing it in errors."""
    normalized = value.strip().lower()
    if not _PRIVATE_KEY_HEX_RE.fullmatch(normalized):
        raise ConfigError("wallet private key must be 64 hexadecimal characters")
    if normalized == "0" * 64:
        raise ConfigError("wallet private key cannot be all zeros")
    return normalized


class GateKeeperSettings(BaseSettings):
    """Strict, fail-closed settings for GateKeeper on Kaspa testnet-10."""

    model_config = SettingsConfigDict(
        env_prefix="",
        extra="forbid",
        case_sensitive=False,
        validate_default=True,
    )

    kaspa_network: str = Field(default=TN10_NETWORK, alias="KASPA_NETWORK")
    kaspa_rest_url: str = Field(default=DEFAULT_KASPA_REST_URL, alias="KASPA_REST_URL")
    gatekeeper_data_dir: Path = Field(default=Path("data/gatekeeper"), alias="GATEKEEPER_DATA_DIR")

    wallet_private_key: SecretStr | None = Field(default=None, alias="GATEKEEPER_WALLET_PRIVATE_KEY")
    wallet_address: str | None = Field(default=None, alias="GATEKEEPER_WALLET_ADDRESS")

    max_per_call_sompi: int = Field(default=DEFAULT_MAX_PER_CALL_SOMPI, gt=0, alias="GATEKEEPER_MAX_PER_CALL_SOMPI")
    max_daily_sompi: int = Field(default=DEFAULT_MAX_DAILY_SOMPI, gt=0, alias="GATEKEEPER_MAX_DAILY_SOMPI")

    http_timeout_seconds: float = Field(default=10.0, gt=0, le=60.0, alias="GATEKEEPER_HTTP_TIMEOUT_SECONDS")
    http_max_retries: int = Field(default=2, ge=0, le=5, alias="GATEKEEPER_HTTP_MAX_RETRIES")

    @field_validator("kaspa_network")
    @classmethod
    def _require_tn10_network(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized != TN10_NETWORK:
            raise ConfigError(f"unsupported network '{value}'; GateKeeper only permits '{TN10_NETWORK}'")
        return normalized

    @field_validator("kaspa_rest_url")
    @classmethod
    def _validate_rest_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        parsed = urlparse(cleaned)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ConfigError("KASPA_REST_URL must be an http:// or https:// URL")
        host = (parsed.hostname or "").lower()
        if host in _MAINNET_API_HOSTS:
            raise ConfigError("mainnet Kaspa REST endpoint is forbidden; use testnet-10")
        return cleaned

    @field_validator("wallet_address")
    @classmethod
    def _validate_wallet_address(cls, value: str | None) -> str | None:
        if value is None or value.strip() == "":
            return None
        return validate_tn10_address(value)

    @field_validator("wallet_private_key")
    @classmethod
    def _validate_wallet_private_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if raw == "":
            return None
        return SecretStr(validate_private_key_hex(raw))

    @model_validator(mode="after")
    def _validate_caps(self) -> GateKeeperSettings:
        if self.max_per_call_sompi > self.max_daily_sompi:
            raise ConfigError("max_per_call_sompi cannot exceed max_daily_sompi")
        return self


def load_settings() -> GateKeeperSettings:
    """Load and validate GateKeeper settings from environment variables (fail-closed)."""
    return GateKeeperSettings()
