"""`get_covenant_params()`: the immutable parameter set of KasGate covenants v2 (for PR 2 / API exposure).

TN10 by default; `get_covenant_params(MAINNET, mainnet_enabled=True)` gives the mainnet set (network byte 0x01,
`kaspa:` prefix) for offline vectors / cutover prep. Fee constants, pins and policy ages are network-independent.
"""

from functools import lru_cache
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from app.covenants import staking, streaming, voucher
from app.covenants._common import (
    COMPILER_VERSION,
    FEE_BPS,
    FEE_DENOMINATOR,
    FEE_PER_MILLE,
    MAX_FEE_BASE_SOMPI,
    MAX_MINER_FEE_SOMPI,
    MAX_SCRIPT_INT,
    MIN_OUT,
    NETWORK_BYTE,
    CovenantError,
    network_for,
    require_int,
)

CLOSE_CUTOFF_BUFFER_DAA: Final = 36_000
"""Stop accepting vouchers / redemptions once `utxo_age >= timeout - CLOSE_CUTOFF_BUFFER_DAA` (~1h at 10 BPS):
the seller must get its close / redeem confirmed before the buyer / holder refund path opens (TN10 policy)."""
MIN_STREAMING_TIMEOUT_AGE_DAA: Final = 72_000
"""TN10 policy floor for a funded streaming vault's `timeout_age_daa` (~2h; must exceed the close cutoff buffer)."""
MIN_VOUCHER_EXPIRY_AGE_DAA: Final = 72_000
"""TN10 policy floor for a funded compute voucher's `expiry_age_daa` (~2h)."""
MIN_UNBOND_AGE_DAA: Final = 36_000
"""TN10 policy floor for a staking vault's `unbond_age_daa` (~1h): the slashing window after `initiate_unbond`."""
MAX_AGE_DAA: Final = 25_920_000
"""TN10 policy ceiling for any relative age (~30 days at 10 BPS)."""


def _validate_age(name: str, value: int, minimum: int) -> int:
    try:
        return require_int(name, value, minimum=minimum, maximum=MAX_AGE_DAA)
    except CovenantError as exc:
        raise CovenantError("bad_vault_age", f"{name} must be within {minimum}..{MAX_AGE_DAA} DAA") from exc


def validate_streaming_timeout(timeout_age_daa: int) -> int:
    """TN10 policy check of a funded streaming vault's refund age (raises `bad_vault_age`)."""
    return _validate_age("timeout_age_daa", timeout_age_daa, MIN_STREAMING_TIMEOUT_AGE_DAA)


def validate_voucher_expiry(expiry_age_daa: int) -> int:
    """TN10 policy check of a funded compute voucher's expiry age (raises `bad_vault_age`)."""
    return _validate_age("expiry_age_daa", expiry_age_daa, MIN_VOUCHER_EXPIRY_AGE_DAA)


def validate_staking_unbond_age(unbond_age_daa: int) -> int:
    """TN10 policy check of a staking vault's unbonding window (raises `bad_vault_age`)."""
    return _validate_age("unbond_age_daa", unbond_age_daa, MIN_UNBOND_AGE_DAA)


def validate_vault_ages(
    *, timeout_age_daa: int | None = None, expiry_age_daa: int | None = None, unbond_age_daa: int | None = None
) -> None:
    """Validate whichever vault ages are given against the TN10 policy floors / ceiling."""
    if timeout_age_daa is not None:
        validate_streaming_timeout(timeout_age_daa)
    if expiry_age_daa is not None:
        validate_voucher_expiry(expiry_age_daa)
    if unbond_age_daa is not None:
        validate_staking_unbond_age(unbond_age_daa)


def accepting_until_age(timeout_age_daa: int, *, buffer_daa: int = CLOSE_CUTOFF_BUFFER_DAA) -> int:
    """Last UTXO age (exclusive) at which the gateway may still accept a voucher / redemption for this vault."""
    timeout = require_int("timeout_age_daa", timeout_age_daa, minimum=1)
    buffer = require_int("buffer_daa", buffer_daa)
    if timeout <= buffer:
        raise CovenantError("bad_vault_age", "timeout must exceed the close cutoff buffer")
    return timeout - buffer


def close_cutoff_reached(*, utxo_age_daa: int, timeout_age_daa: int, buffer_daa: int = CLOSE_CUTOFF_BUFFER_DAA) -> bool:
    """True once the gateway must stop accepting vouchers and close (refund path opens at `timeout_age_daa`)."""
    age = require_int("utxo_age_daa", utxo_age_daa)
    return age >= accepting_until_age(timeout_age_daa, buffer_daa=buffer_daa)


_FROZEN: Final = ConfigDict(strict=True, frozen=True, extra="forbid")


class EntrypointPin(BaseModel):
    model_config = _FROZEN

    name: str
    dispatch_tag: str
    """4-byte selector, lowercase hex."""


class DomainTag(BaseModel):
    model_config = _FROZEN

    tag: str
    tag_hash: str
    """SHA256(tag), lowercase hex; the digest is SHA256(tag_hash || tag_hash || message)."""


class ContractPin(BaseModel):
    model_config = _FROZEN

    name: str
    source_file: str
    source_sha256: str
    entrypoints: tuple[EntrypointPin, ...]
    domain_tags: tuple[DomainTag, ...]


class CovenantParams(BaseModel):
    """Covenant parameters for one network (TN10 by default; mainnet only via an explicit opt-in)."""

    model_config = _FROZEN

    network: Literal["kaspa:testnet-10", "kaspa:mainnet"]
    address_prefix: Literal["kaspatest", "kaspa"]
    network_byte: Literal[2, 1]
    compiler_version: str
    min_out_sompi: int
    fee_per_mille: int
    fee_bps: int
    fee_rule: str
    max_miner_fee_sompi: int
    max_script_int: int
    max_fee_base_sompi: int
    close_cutoff_buffer_daa: int
    min_streaming_timeout_age_daa: int
    min_voucher_expiry_age_daa: int
    min_unbond_age_daa: int
    max_age_daa: int
    min_stake_funding_sompi: int
    staking_state_active: int
    staking_state_unbonding: int
    min_stake_sompi: int
    unbond_age_daa: int
    streaming_timeout_age_daa: int
    voucher_expiry_age_daa: int
    streaming_vault: ContractPin
    node_staking_vault: ContractPin
    compute_voucher: ContractPin


def _pin(name: str, source_file: str, sha: str, tags: dict[str, bytes], domains: dict[str, bytes]) -> ContractPin:
    return ContractPin(
        name=name,
        source_file=source_file,
        source_sha256=sha,
        entrypoints=tuple(EntrypointPin(name=k, dispatch_tag=tags[k].hex()) for k in sorted(tags)),
        domain_tags=tuple(DomainTag(tag=k, tag_hash=domains[k].hex()) for k in sorted(domains)),
    )


def get_covenant_params(network: object = NETWORK_BYTE, *, mainnet_enabled: bool = False) -> CovenantParams:
    """The frozen covenant parameter set of `network` (TN10 by default; same instance on every call).

    Mainnet fails closed with `wrong_network` unless `mainnet_enabled=True` is passed explicitly.
    """
    return _covenant_params(network_for(network, mainnet_enabled=mainnet_enabled).network_byte)


@lru_cache(maxsize=2)
def _covenant_params(network_byte: bytes) -> CovenantParams:
    net = network_for(network_byte, mainnet_enabled=True)  # already gated by get_covenant_params
    return CovenantParams(
        network=net.network_id,
        address_prefix=net.address_prefix,
        network_byte=net.network_byte[0],
        compiler_version=COMPILER_VERSION,
        min_out_sompi=MIN_OUT,
        fee_per_mille=FEE_PER_MILLE,
        fee_bps=FEE_BPS,
        fee_rule=f"fee = max(ceil(amount * {FEE_PER_MILLE} / {FEE_DENOMINATOR}), {MIN_OUT})",
        max_miner_fee_sompi=MAX_MINER_FEE_SOMPI,
        max_script_int=MAX_SCRIPT_INT,
        max_fee_base_sompi=MAX_FEE_BASE_SOMPI,
        close_cutoff_buffer_daa=CLOSE_CUTOFF_BUFFER_DAA,
        min_streaming_timeout_age_daa=MIN_STREAMING_TIMEOUT_AGE_DAA,
        min_voucher_expiry_age_daa=MIN_VOUCHER_EXPIRY_AGE_DAA,
        min_unbond_age_daa=MIN_UNBOND_AGE_DAA,
        max_age_daa=MAX_AGE_DAA,
        min_stake_funding_sompi=staking.MIN_STAKE_FUNDING_SOMPI,
        staking_state_active=staking.STATE_ACTIVE,
        staking_state_unbonding=staking.STATE_UNBONDING,
        min_stake_sompi=staking.MIN_STAKE_SOMPI,
        unbond_age_daa=staking.UNBOND_AGE_DAA,
        streaming_timeout_age_daa=streaming.TIMEOUT_AGE_DAA,
        voucher_expiry_age_daa=voucher.EXPIRY_AGE_DAA,
        streaming_vault=_pin(
            "StreamingVault",
            streaming.SOURCE_PATH.name,
            streaming.SOURCE_SHA256,
            dict(streaming.DISPATCH_TAGS),
            {streaming.STREAMING_TAG: streaming.STREAMING_TAG_HASH},
        ),
        node_staking_vault=_pin(
            "NodeStakingVault",
            staking.SOURCE_PATH.name,
            staking.SOURCE_SHA256,
            dict(staking.DISPATCH_TAGS),
            {staking.EQUIVOCATION_TAG: staking.EQUIVOCATION_TAG_HASH},
        ),
        compute_voucher=_pin(
            "ComputeVoucher",
            voucher.SOURCE_PATH.name,
            voucher.SOURCE_SHA256,
            dict(voucher.DISPATCH_TAGS),
            {voucher.TRANSFER_TAG: voucher.TRANSFER_TAG_HASH, voucher.REDEMPTION_TAG: voucher.REDEMPTION_TAG_HASH},
        ),
    )
