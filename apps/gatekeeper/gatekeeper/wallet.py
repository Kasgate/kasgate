"""Dedicated Kaspa wallet wrapper (`kaspatest:` on testnet-10, `kaspa:` on mainnet, zero secret logging)."""

from __future__ import annotations

import secrets
from decimal import Decimal

from kaspa import PrivateKey
from pydantic import SecretStr

from gatekeeper.config import (
    MAINNET_NETWORK,
    SOMPI_PER_KAS,
    TN10_NETWORK,
    ConfigError,
    GateKeeperSettings,
    validate_address_for_network,
    validate_network,
    validate_private_key_hex,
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
    """Dedicated Kaspa wallet bound to one network (`kaspatest:` on testnet-10, `kaspa:` on mainnet).

    Private key material is held privately as a `SecretStr` and is never logged, printed,
    or included in `repr()`/`str()` output.
    """

    def __init__(
        self,
        *,
        private_key_hex: SecretStr | str | None = None,
        address: str | None = None,
        network: str = TN10_NETWORK,
    ) -> None:
        self._network = validate_network(network)
        self._private_key: SecretStr | None = None
        self._public_key_hex: str | None = None

        if private_key_hex is not None:
            raw_hex = private_key_hex.get_secret_value() if isinstance(private_key_hex, SecretStr) else private_key_hex
            validated_hex = validate_private_key_hex(raw_hex)
            try:
                key_obj = PrivateKey(validated_hex)
                pub_obj = key_obj.to_public_key()
                hrp = "mainnet" if self._network == MAINNET_NETWORK else "testnet"
                derived_address = validate_address_for_network(pub_obj.to_address(hrp).to_string(), self._network)
            except ConfigError:
                raise
            except Exception as exc:
                raise WalletError(f"failed to derive {self._network} address from private key") from exc

            if address is not None:
                expected = validate_address_for_network(address, self._network)
                if expected != derived_address:
                    raise ConfigError(f"configured wallet_address does not match derived {self._network} key address")

            self._private_key = SecretStr(validated_hex)
            self._public_key_hex = str(pub_obj.to_string()).lower()
            self._address = derived_address
        elif address is not None:
            self._address = validate_address_for_network(address, self._network)
        else:
            raise ConfigError("TN10Wallet requires either private_key_hex or an address on its configured network")

    @classmethod
    def generate(cls, network: str = TN10_NETWORK) -> TN10Wallet:
        """Generate a fresh random secp256k1 wallet on `network` (testnet-10 by default)."""
        raw_hex = secrets.token_hex(32)
        return cls(private_key_hex=SecretStr(raw_hex), network=network)

    @classmethod
    def watch_only(cls, address: str, network: str = TN10_NETWORK) -> TN10Wallet:
        """Create a watch-only wallet for an address on `network` (testnet-10 by default)."""
        return cls(address=address, network=network)

    @classmethod
    def from_settings(cls, settings: GateKeeperSettings) -> TN10Wallet:
        """Build a TN10Wallet from validated `GateKeeperSettings`."""
        return cls(
            private_key_hex=settings.wallet_private_key,
            address=settings.wallet_address,
            network=settings.kaspa_network,
        )

    @property
    def network(self) -> str:
        return self._network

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
        return f"TN10Wallet(network={self._network!r}, address={self._address!r}, can_sign={self.can_sign!r})"

    def __str__(self) -> str:
        return self.__repr__()
