"""`get_covenant_params()`: the immutable TN10 parameter set of KasGate covenants v2 (for PR 2 / API exposure)."""

from functools import lru_cache
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from app.covenants import staking, streaming, voucher
from app.covenants._common import (
    ADDRESS_PREFIX,
    COMPILER_VERSION,
    FEE_BPS,
    FEE_DENOMINATOR,
    FEE_PER_MILLE,
    MAX_MINER_FEE_SOMPI,
    MAX_SCRIPT_INT,
    MIN_OUT,
    NETWORK_BYTE,
    NETWORK_ID,
)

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
    """TN10-only parameters. Mainnet values are reserved for Kyle and deliberately not representable here."""

    model_config = _FROZEN

    network: Literal["kaspa:testnet-10"]
    address_prefix: Literal["kaspatest"]
    network_byte: Literal[2]
    compiler_version: str
    min_out_sompi: int
    fee_per_mille: int
    fee_bps: int
    fee_rule: str
    max_miner_fee_sompi: int
    max_script_int: int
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


@lru_cache(maxsize=1)
def get_covenant_params() -> CovenantParams:
    """The single, frozen TN10 covenant parameter set (same instance on every call)."""
    return CovenantParams(
        network=NETWORK_ID,
        address_prefix=ADDRESS_PREFIX,
        network_byte=NETWORK_BYTE[0],
        compiler_version=COMPILER_VERSION,
        min_out_sompi=MIN_OUT,
        fee_per_mille=FEE_PER_MILLE,
        fee_bps=FEE_BPS,
        fee_rule=f"fee = max(ceil(amount * {FEE_PER_MILLE} / {FEE_DENOMINATOR}), {MIN_OUT})",
        max_miner_fee_sompi=MAX_MINER_FEE_SOMPI,
        max_script_int=MAX_SCRIPT_INT,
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
