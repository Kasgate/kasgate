"""Dedicated Kaspa testnet-10 wallet wrapper (`kaspatest:` only, zero secret logging)."""

from __future__ import annotations

import secrets
from decimal import Decimal
from typing import Literal

from kaspa import PrivateKey
from pydantic import SecretStr

from gatekeeper.config import (
    SOMPI_PER_KAS,
    TN10_NETWORK,
    ConfigError,
    GateKeeperSettings,
    validate_private_key_hex,
    validate_tn10_address,
)
from gatekeeper.l1_data import AddressSummary, L1DataClient


def sompi_to_kas(sompi: int) -> Decimal:
    """Convert an integer sompi amount to KAS as an exact Decimal."""
    if isinstance(sompi, bool) or not isinstance(sompi, int) or sompi < 0:
        raise ValueError("sompi must be a non-negative integer")
    return Decimal(sompi) / Decimal(SOMPI_PER_KAS)


def kas_to_sompi(kas: Decimal | str | int) -> int:
    """Convert a KAS amount to integer sompi (must be an exact whole number of sompi)."""
    if isinstance(kas, bool):
        raise ValueError("kas cannot be a boolean")
    amount = Decimal(str(kas))
    if not amount.is_finite() or amount < 0:
        raise ValueError("kas must be a finite non-negative amount")
    sompi = amount * Decimal(SOMPI_PER_KAS)
    if sompi != sompi.to_integral_value():
        raise ValueError("kas amount has more than 8 decimal places")
    return int(sompi)


class WalletError(RuntimeError):
    """Raised on wallet configuration or signing capability errors."""


class TN10Wallet:
    """Dedicated Kaspa testnet-10 wallet (`kaspatest:` only).

    Private key material is held privately as a `SecretStr` and is never logged, printed,
    or included in `repr()`/`str()` output.
    """

    def __init__(
        self,
        *,
        private_key_hex: SecretStr | str | None = None,
        address: str | None = None,
    ) -> None:
        self._private_key: SecretStr | None = None
        self._public_key_hex: str | None = None

        if private_key_hex is not None:
            raw_hex = private_key_hex.get_secret_value() if isinstance(private_key_hex, SecretStr) else private_key_hex
            validated_hex = validate_private_key_hex(raw_hex)
            try:
                key_obj = PrivateKey(validated_hex)
                pub_obj = key_obj.to_public_key()
                derived_address = validate_tn10_address(pub_obj.to_address("testnet").to_string())
            except ConfigError:
                raise
            except Exception as exc:
                raise WalletError("failed to derive testnet-10 address from private key") from exc

            if address is not None:
                expected = validate_tn10_address(address)
                if expected != derived_address:
                    raise ConfigError("configured wallet_address does not match derived testnet-10 key address")

            self._private_key = SecretStr(validated_hex)
            self._public_key_hex = str(pub_obj.to_string()).lower()
            self._address = derived_address
        elif address is not None:
            self._address = validate_tn10_address(address)
        else:
            raise ConfigError("TN10Wallet requires either private_key_hex or a kaspatest: address")

    @classmethod
    def generate(cls) -> TN10Wallet:
        """Generate a fresh random secp256k1 testnet-10 wallet."""
        raw_hex = secrets.token_hex(32)
        return cls(private_key_hex=SecretStr(raw_hex))

    @classmethod
    def watch_only(cls, address: str) -> TN10Wallet:
        """Create a watch-only testnet-10 wallet for a `kaspatest:` address."""
        return cls(address=address)

    @classmethod
    def from_settings(cls, settings: GateKeeperSettings) -> TN10Wallet:
        """Build a TN10Wallet from validated `GateKeeperSettings`."""
        return cls(
            private_key_hex=settings.wallet_private_key,
            address=settings.wallet_address,
        )

    @property
    def network(self) -> Literal["kaspa:testnet-10"]:
        return TN10_NETWORK

    @property
    def address(self) -> str:
        return self._address

    @property
    def public_key_hex(self) -> str | None:
        return self._public_key_hex

    @property
    def can_sign(self) -> bool:
        return self._private_key is not None

    def to_kaspa_private_key(self) -> PrivateKey:
        """Return a `kaspa.PrivateKey` instance for local signing (never log or print)."""
        if self._private_key is None:
            raise WalletError("wallet is watch-only and cannot sign transactions")
        return PrivateKey(self._private_key.get_secret_value())

    async def get_address_summary(self, l1: L1DataClient) -> AddressSummary:
        """Fetch current testnet-10 balance and UTXO count for this wallet's address."""
        return await l1.get_address_summary(self._address)

    async def get_balance_sompi(self, l1: L1DataClient) -> int:
        """Fetch this wallet's current confirmed balance in sompi."""
        summary = await self.get_address_summary(l1)
        return summary.balance_sompi

    async def get_balance_kas(self, l1: L1DataClient) -> Decimal:
        """Fetch this wallet's current confirmed balance in KAS."""
        return sompi_to_kas(await self.get_balance_sompi(l1))

    def __repr__(self) -> str:
        return f"TN10Wallet(network={TN10_NETWORK!r}, address={self._address!r}, can_sign={self.can_sign!r})"

    def __str__(self) -> str:
        return self.__repr__()
