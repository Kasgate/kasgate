"""Relay settings, read from RELAY_* environment variables."""

from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ADDRESS_PREFIX = {"testnet-10": "kaspatest", "mainnet": "kaspa"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="RELAY_", extra="ignore", strict=False, frozen=True
    )

    origin_secret: SecretStr = Field(min_length=43)
    kaspad_wrpc_url: str = Field(pattern=r"^wss?://")
    network: Literal["testnet-10", "mainnet"] = "testnet-10"
    enable_tx_submit: bool = False
    rate_per_second: float = Field(default=10, gt=0)
    rate_burst: int = Field(default=20, ge=1)
    tx_submit_rate_per_second: float = Field(default=1, gt=0)
    tx_submit_burst: int = Field(default=2, ge=1)
    upstream_timeout_seconds: float = Field(default=10, gt=0)

    @field_validator("origin_secret")
    @classmethod
    def _secret_chars(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value()
        if not all(c.isalnum() or c in "-_=" for c in raw):
            raise ValueError("RELAY_ORIGIN_SECRET must be urlsafe base64")
        return v

    @property
    def address_prefix(self) -> str:
        return ADDRESS_PREFIX[self.network]
