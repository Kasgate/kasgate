"""kasgate-channels-v1 protocol pieces shared by the buyer and the merchant helper (testnet-10 only).

Built exactly to `docs/CONTRACTS.md` (channels-v1) and `/workspace/kasgate-channels-v1.md`:

* the pinned covenant source (`channel.sil`, sha256 `SOURCE_SHA256`) is bundled and compiled locally with the
  `kaspa==2.1.0` SilverScript compiler; constructor arguments are
  `(buyer, merchant, treasury_spk, network=0x02, timeout_daa, max_miner_fee_sompi)`;
* voucher digest = ``SHA256(TAG_HASH || TAG_HASH || network || covenant_id || u64le(sequence) || u64le(settled))``
  with ``TAG_HASH = SHA256("KasGate-Channel-Voucher-v1")``, signed with BIP-340 by the buyer key; `settled` is at most
  ``MAX_FEE_BASE_SOMPI`` (so ``settled * 15 + 999`` fits int64 in the script) and `covenant_id` is never all zero;
* the voucher header is unpadded base64url of the JCS (sorted keys, no whitespace) JSON
  ``{covenant_id, sequence, settled_sompi, sig}``;
* close fee = ``max(ceil(settled * 15 / 1000), 20_000_000)``; a close needs ``settled - fee >= 20_000_000``.

Pydantic v2: request models forbid unknown fields, response models ignore them and keep typed, required fields.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import kaspa
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from .exceptions import ChannelNetworkError, ChannelProtocolError

SOURCE_PATH: Final = Path(__file__).with_name("channel.sil")
SOURCE_SHA256: Final = (
    "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
)
COMPILER_VERSION: Final = (
    "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)"
)
VOUCHER_TAG: Final = "KasGate-Channel-Voucher-v1"
OPEN_TAG: Final = "KasGate-Channel-Open-v1"
OPEN_DOMAIN: Final = "kasgate-channel-open-v1"
OPEN_NETWORK_LINE: Final = "testnet-10"
HEADER_CHANNEL_VOUCHER: Final = "X-KasGate-Channel-Voucher"
CHANNEL_SCHEME: Final = "kasgate-channel-v1"
CHANNEL_REJECTED: Final = "channel_payment_rejected"

NETWORK_BYTE_TESTNET: Final = 0x02
NETWORK_BYTE_MAINNET: Final = 0x01
TIMEOUT_DAA: Final = 864_000
MAX_MINER_FEE_SOMPI: Final = 2_000_000
MIN_OUTPUT_SOMPI: Final = 20_000_000
FEE_FLOOR_SOMPI: Final = 20_000_000
SAFETY_MARGIN_DAA: Final = 36_000
MAX_SCRIPT_INT: Final = 2**63 - 1
# (2**63 - 1 - 999) // 15: the largest `settled` for which `settled * 15 + 999` fits int64 (== channel.sil MAX_FEE_BASE).
MAX_FEE_BASE_SOMPI: Final = (MAX_SCRIPT_INT - 999) // 15
ZERO_COVENANT_ID: Final = bytes(32)
MAX_VOUCHER_HEADER_CHARS: Final = 1024
CLOSE_DISPATCH_TAG: Final = bytes.fromhex("ecabfcc8")
REFUND_DISPATCH_TAG: Final = bytes.fromhex("17a2027b")

TESTNET_NAMES: Final = frozenset({"testnet-10", "kaspa:testnet-10"})
MAINNET_NAMES: Final = frozenset({"mainnet", "kaspa:mainnet"})

SLUG_RE: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$"
)  # the gateway's SLUG_RE
_HEX32_RE: Final = re.compile(r"^[0-9a-f]{64}$")

Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
Sompi = Annotated[StrictInt, Field(ge=0, le=MAX_SCRIPT_INT)]
PositiveSompi = Annotated[StrictInt, Field(gt=0, le=MAX_SCRIPT_INT)]
PositiveSettledSompi = Annotated[StrictInt, Field(gt=0, le=MAX_FEE_BASE_SOMPI)]


def resolve_network(
    network: str, *, allow_mainnet: bool = False
) -> Literal["testnet-10"]:
    """Mainnet is refused unless explicitly allowed, and even then channels-v1 only exists on testnet-10."""
    if network in MAINNET_NAMES:
        if not allow_mainnet:
            raise ChannelNetworkError(
                "mainnet is refused: kasgate-channels-v1 exists on testnet-10 only (there is no mainnet contract)"
            )
        raise ChannelNetworkError(
            "kasgate-channels-v1 has no mainnet contract: the gateway only serves testnet-10"
        )
    if network not in TESTNET_NAMES:
        raise ChannelNetworkError(
            f"unsupported network {network!r}; channels-v1 supports testnet-10"
        )
    return "testnet-10"


# ----------------------------------------------------------------------------------------------- models


class ChannelParams(BaseModel):
    """Response of `GET /v1/channels/params?slug=` (unknown fields ignored, listed fields required)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    network: Literal["testnet-10"]
    merchant_pubkey: Hex32
    treasury_address: StrictStr
    timeout_daa: PositiveSompi
    min_capacity_sompi: PositiveSompi
    max_miner_fee_sompi: PositiveSompi
    price_sompi: PositiveSompi
    source_sha256: Hex32
    compiler_version: StrictStr
    voucher_tag: StrictStr


class ChannelOpenRequest(BaseModel):
    """Body of `POST /v1/channels` (gateway `ChannelOpenIn`, extra=forbid).

    `buyer_sig` is the BIP-340 signature of `channel_open_digest` over exactly the other fields of this body (build it
    with `ChannelOpenRequest.signed`); `merchant_pubkey` and `expected_price_sompi` are optional and are left out of
    the JSON when `None` (`model_dump(mode="json", exclude_none=True)`)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slug: Annotated[str, Field(min_length=1, max_length=64)]
    funding_txid: Hex32
    output_index: Annotated[int, Field(ge=0, le=2**32 - 1)]
    buyer_pubkey: Hex32
    capacity_sompi: Annotated[int, Field(ge=1, le=MAX_SCRIPT_INT)]
    buyer_sig: Hex64
    merchant_pubkey: Hex32 | None = None
    expected_price_sompi: PositiveSompi | None = None

    @classmethod
    def signed(
        cls,
        key: kaspa.PrivateKey,
        *,
        slug: str,
        funding_txid: str,
        output_index: int,
        buyer_pubkey: str,
        capacity_sompi: int,
        merchant_pubkey: str | None = None,
        expected_price_sompi: int | None = None,
    ) -> ChannelOpenRequest:
        """The request with `buyer_sig` computed over exactly the fields it carries (including `merchant_pubkey`)."""
        if xonly_pubkey_hex(key) != buyer_pubkey:
            raise ChannelProtocolError(
                "buyer_pubkey is not the public key of the signing key"
            )
        digest = channel_open_digest(
            slug,
            funding_txid,
            output_index,
            buyer_pubkey,
            capacity_sompi,
            merchant_pubkey,
        )
        return cls(
            slug=slug,
            funding_txid=funding_txid,
            output_index=output_index,
            buyer_pubkey=buyer_pubkey,
            capacity_sompi=capacity_sompi,
            buyer_sig=sign_digest_bip340(digest, key).hex(),
            merchant_pubkey=merchant_pubkey,
            expected_price_sompi=expected_price_sompi,
        )

    def to_json_body(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class ChannelOpenResponse(BaseModel):
    """`201` answer of `POST /v1/channels`. `slug` and `price_sompi` are optional here only so that a gateway that
    omits them is reported by the buyer with a clear error instead of a parse failure."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    channel_id: Hex32
    slug: Any = None  # any JSON value: the buyer compares it strictly (a non-string is a mismatch)
    price_sompi: Any = None


class Voucher(BaseModel):
    """Buyer-signed cumulative voucher: the header payload `{covenant_id, sequence, settled_sompi, sig}`."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    covenant_id: Hex32
    sequence: Annotated[int, Field(ge=1, le=MAX_SCRIPT_INT)]
    settled_sompi: PositiveSettledSompi
    sig: Hex64

    @field_validator("covenant_id")
    @classmethod
    def _covenant_id_not_zero(cls, value: str) -> str:
        if value == ZERO_COVENANT_ID.hex():
            raise ValueError("covenant_id must not be all zero")
        return value


class VoucherRead(BaseModel):
    """Voucher as returned by the merchant API (unknown fields ignored)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    covenant_id: Hex32
    sequence: Sompi
    settled_sompi: Sompi
    sig: Hex64


class ChannelRead(BaseModel):
    """Merchant API channel object; only the fields the SDK relies on are declared (all required)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    channel_id: Hex32
    covenant_id: Hex32
    slug: StrictStr
    status: Literal["open", "closed", "refunded"]
    buyer_pubkey: Hex32
    capacity_sompi: Sompi
    funding_tx_id: Hex32
    output_index: Sompi
    last_sequence: Sompi
    last_settled_sompi: Sompi
    open_daa: Sompi
    timeout_daa: Sompi
    closable: bool
    # Snapshot taken by the gateway at open (kasgate-channels-v1, #35). Optional ONLY so the close can raise a clear
    # `ChannelSnapshotMissingError` instead of a validation error; a close never proceeds without both.
    merchant_pubkey: Hex32 | None = None
    script_public_key: Annotated[str, Field(pattern=r"^[0-9a-f]+$")] | None = None


class ChannelLatest(BaseModel):
    """`GET /v1/merchant/channels/{id}/latest`: `voucher` is null before the first accepted voucher."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    channel: ChannelRead
    voucher: VoucherRead | None


# ----------------------------------------------------------------------------------------------- math


def close_fee(settled_sompi: int) -> int:
    """Treasury fee of a close: max(ceil(settled * 15 / 1000), 20_000_000), exact to the sompi."""
    if not 0 <= settled_sompi <= MAX_FEE_BASE_SOMPI:
        raise ChannelProtocolError("settled_sompi outside 0..MAX_FEE_BASE_SOMPI")
    return max(-(-settled_sompi * 15 // 1000), FEE_FLOOR_SOMPI)


def closable(settled_sompi: int) -> bool:
    """The contract needs `settled - fee >= 0.2 KAS` (i.e. settled >= 0.4 KAS)."""
    return (
        settled_sompi > 0
        and settled_sompi - close_fee(settled_sompi) >= MIN_OUTPUT_SOMPI
    )


def fits_capacity(settled_sompi: int, capacity_sompi: int) -> bool:
    """The gateway's pay rule: `settled + fee(settled) + 0.2 KAS + max_miner_fee <= capacity`.

    A `settled` above `MAX_FEE_BASE_SOMPI` never fits: the covenant rejects it (int64 overflow guard)."""
    if settled_sompi > MAX_FEE_BASE_SOMPI:
        return False
    return (
        settled_sompi
        + close_fee(settled_sompi)
        + MIN_OUTPUT_SOMPI
        + MAX_MINER_FEE_SOMPI
        <= capacity_sompi
    )


def voucher_message(
    network_byte: int, covenant_id: bytes, sequence: int, settled_sompi: int
) -> bytes:
    if len(covenant_id) != 32:
        raise ChannelProtocolError("covenant_id must be 32 bytes")
    if covenant_id == ZERO_COVENANT_ID:
        raise ChannelProtocolError("covenant_id must not be all zero")
    if not 0 <= sequence <= MAX_SCRIPT_INT:
        raise ChannelProtocolError("sequence outside 0..2**63-1")
    if not 0 <= settled_sompi <= MAX_FEE_BASE_SOMPI:
        raise ChannelProtocolError("settled_sompi outside 0..MAX_FEE_BASE_SOMPI")
    return (
        bytes([network_byte])
        + covenant_id
        + sequence.to_bytes(8, "little")
        + settled_sompi.to_bytes(8, "little")
    )


def voucher_digest(
    covenant_id: bytes,
    sequence: int,
    settled_sompi: int,
    network_byte: int = NETWORK_BYTE_TESTNET,
) -> bytes:
    """Tagged hash (BIP-340 construction) that the buyer signs and the covenant checks with CSFS."""
    tag_hash = hashlib.sha256(VOUCHER_TAG.encode("ascii")).digest()
    return hashlib.sha256(
        tag_hash
        + tag_hash
        + voucher_message(network_byte, covenant_id, sequence, settled_sompi)
    ).digest()


def channel_open_message(
    slug: str,
    funding_txid: str,
    output_index: int,
    buyer_pubkey: str,
    capacity_sompi: int,
    merchant_pubkey: str | None = None,
) -> bytes:
    """Message signed by the buyer to register a channel (`POST /v1/channels` `buyer_sig`): eight lines joined by LF,
    no trailing LF: `kasgate-channel-open-v1`, `testnet-10`, slug, funding_txid, output_index (decimal), buyer_pubkey,
    capacity_sompi (decimal) and merchant_pubkey (64 lowercase hex exactly as the request sends it, or an EMPTY line
    when the request carries none). Every field is validated so that no value can contain an LF."""
    if not isinstance(slug, str) or SLUG_RE.fullmatch(slug) is None:
        raise ChannelProtocolError(
            "slug must match ^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$"
        )
    for name, value in (("funding_txid", funding_txid), ("buyer_pubkey", buyer_pubkey)):
        if not isinstance(value, str) or _HEX32_RE.fullmatch(value) is None:
            raise ChannelProtocolError(f"{name} must be 64 lowercase hex characters")
    if merchant_pubkey is not None and (
        not isinstance(merchant_pubkey, str)
        or _HEX32_RE.fullmatch(merchant_pubkey) is None
    ):
        raise ChannelProtocolError(
            "merchant_pubkey must be 64 lowercase hex characters"
        )
    for name, number, low, high in (
        ("output_index", output_index, 0, 2**32 - 1),
        ("capacity_sompi", capacity_sompi, 1, MAX_SCRIPT_INT),
    ):
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or not low <= number <= high
        ):
            raise ChannelProtocolError(f"{name} must be an integer in {low}..{high}")
    lines = (
        OPEN_DOMAIN,
        OPEN_NETWORK_LINE,
        slug,
        funding_txid,
        str(output_index),
        buyer_pubkey,
        str(capacity_sompi),
        "" if merchant_pubkey is None else merchant_pubkey,
    )
    return "\n".join(lines).encode("ascii")


def channel_open_digest(
    slug: str,
    funding_txid: str,
    output_index: int,
    buyer_pubkey: str,
    capacity_sompi: int,
    merchant_pubkey: str | None = None,
) -> bytes:
    """`SHA256(SHA256(tag) || SHA256(tag) || message)` with tag `KasGate-Channel-Open-v1` (same construction as
    `voucher_digest`; the distinct tag keeps open signatures and vouchers apart)."""
    tag_hash = hashlib.sha256(OPEN_TAG.encode("ascii")).digest()
    return hashlib.sha256(
        tag_hash
        + tag_hash
        + channel_open_message(
            slug,
            funding_txid,
            output_index,
            buyer_pubkey,
            capacity_sompi,
            merchant_pubkey,
        )
    ).digest()


def encode_voucher_header(voucher: Voucher) -> str:
    """Unpadded base64url of the JCS JSON (sorted keys, no whitespace; all values are ASCII hex or integers)."""
    payload = {
        "covenant_id": voucher.covenant_id,
        "sequence": voucher.sequence,
        "settled_sompi": voucher.settled_sompi,
        "sig": voucher.sig,
    }
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    header = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    if len(header) > MAX_VOUCHER_HEADER_CHARS:
        raise ChannelProtocolError("voucher header exceeds 1024 characters")
    return header


def decode_voucher_header(value: str) -> Voucher:
    """Inverse of `encode_voucher_header`; rejects padding, non-canonical JSON and extra fields."""
    if not value or len(value) > MAX_VOUCHER_HEADER_CHARS or "=" in value:
        raise ChannelProtocolError("malformed voucher header")
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        voucher = Voucher.model_validate_json(raw)
    except (binascii.Error, ValueError, ValidationError) as exc:
        raise ChannelProtocolError("malformed voucher header") from exc
    if encode_voucher_header(voucher) != value:
        raise ChannelProtocolError("voucher header is not canonical")
    return voucher


# ----------------------------------------------------------------------------------------------- keys


def parse_private_key_hex(value: str) -> kaspa.PrivateKey:
    text = value.strip()
    if len(text) != 64:
        raise ChannelProtocolError("private key must be 64 hex characters")
    try:
        bytes.fromhex(text)
        return kaspa.PrivateKey(text)
    except Exception as exc:  # the message must never include the key
        raise ChannelProtocolError("private key is not valid hex") from exc


def xonly_pubkey_hex(key: kaspa.PrivateKey) -> str:
    return str(key.to_public_key().to_x_only_public_key().to_string())


def sign_digest_bip340(digest: bytes, key: kaspa.PrivateKey) -> bytes:
    """64-byte BIP-340 Schnorr signature of a raw 32-byte digest (`sign_script_hash` returns push+sig+hashtype)."""
    if len(digest) != 32:
        raise ChannelProtocolError("digest must be 32 bytes")
    raw = bytes.fromhex(kaspa.sign_script_hash(digest.hex(), key))
    if len(raw) != 66 or raw[0] != 0x41:
        raise ChannelProtocolError("unexpected signature encoding from the kaspa SDK")
    return raw[1:65]


def p2pk_spk(pubkey: bytes) -> bytes:
    """Serialized P2PK script public key (u16 BE version || script) of an x-only key."""
    return b"\x00\x00\x20" + pubkey + b"\xac"


# ----------------------------------------------------------------------------------------------- compile


@lru_cache(maxsize=1)
def load_source() -> str:
    raw = SOURCE_PATH.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != SOURCE_SHA256:
        raise ChannelProtocolError(
            f"bundled channel.sil sha256 {digest} differs from the pinned {SOURCE_SHA256}"
        )
    return raw.decode("utf-8")


def spk_bytes_of_address(address: str) -> bytes:
    spk = kaspa.pay_to_address_script(kaspa.Address(address))
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def verify_params(
    params: ChannelParams, *, expected_voucher_tag: str = VOUCHER_TAG
) -> None:
    """Refuse anything that differs from the pinned contract before a single sompi is committed."""
    if params.source_sha256 != SOURCE_SHA256:
        raise ChannelProtocolError(
            "gateway source_sha256 differs from the pinned channel.sil"
        )
    load_source()
    if params.compiler_version != COMPILER_VERSION:
        raise ChannelProtocolError(
            "gateway compiler_version differs from the pinned compiler"
        )
    if params.voucher_tag != expected_voucher_tag:
        raise ChannelProtocolError("gateway voucher_tag differs from the contract")
    if params.timeout_daa != TIMEOUT_DAA:
        raise ChannelProtocolError(
            f"gateway timeout_daa {params.timeout_daa} differs from the contract {TIMEOUT_DAA}"
        )
    if params.max_miner_fee_sompi != MAX_MINER_FEE_SOMPI:
        raise ChannelProtocolError(
            "gateway max_miner_fee_sompi differs from the contract"
        )
    if not params.treasury_address.startswith("kaspatest:"):
        raise ChannelProtocolError("treasury_address is not a kaspatest: address")


@lru_cache(maxsize=256)
def _compile(
    buyer: bytes,
    merchant: bytes,
    treasury_spk: bytes,
    timeout_daa: int,
    max_miner_fee: int,
) -> Any:
    from kaspa.experimental import silverscript

    constructor = [
        buyer,
        merchant,
        treasury_spk,
        bytes([NETWORK_BYTE_TESTNET]),
        timeout_daa,
        max_miner_fee,
    ]
    return silverscript.compile(load_source(), constructor)


def compile_channel(params: ChannelParams, buyer_pubkey_hex: str) -> Any:
    """The compiled covenant for `(buyer, params)`; deterministic, cached."""
    verify_params(params)
    try:
        return _compile(
            bytes.fromhex(buyer_pubkey_hex),
            bytes.fromhex(params.merchant_pubkey),
            spk_bytes_of_address(params.treasury_address),
            params.timeout_daa,
            params.max_miner_fee_sompi,
        )
    except ChannelProtocolError:
        raise
    except Exception as exc:
        raise ChannelProtocolError(
            f"could not compile the channel covenant: {exc}"
        ) from exc


def redeem_script(params: ChannelParams, buyer_pubkey_hex: str) -> bytes:
    return bytes(compile_channel(params, buyer_pubkey_hex).bytecode)


def _bin(data: bytes) -> Any:
    """The kaspa SDK accepts `bytes` wherever its stubs say `Binary`."""
    return data


def p2sh_spk_object(redeem: bytes) -> kaspa.ScriptPublicKey:
    return kaspa.ScriptBuilder.from_script(
        _bin(redeem)
    ).create_pay_to_script_hash_script()


def spk_bytes(spk: Any) -> bytes:
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def expected_script_public_key(params: ChannelParams, buyer_pubkey_hex: str) -> bytes:
    """P2SH script public key (u16 BE version || script) of the channel; the gateway requires an exact match."""
    return spk_bytes(p2sh_spk_object(redeem_script(params, buyer_pubkey_hex)))


def channel_address(params: ChannelParams, buyer_pubkey_hex: str) -> str:
    spk = p2sh_spk_object(redeem_script(params, buyer_pubkey_hex))
    return str(kaspa.address_from_script_public_key(spk, "testnet").to_string())


def spk_hex_of_entry(value: Any) -> str:
    """Serialized script public key hex from an RPC entry (dict, SDK object or already serialized hex)."""
    if isinstance(value, str):
        return value.lower()
    if isinstance(value, dict):
        version, script = value.get("version"), value.get("script")
    else:
        version, script = (
            getattr(value, "version", None),
            getattr(value, "script", None),
        )
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or not isinstance(script, str)
    ):
        raise ChannelProtocolError("malformed scriptPublicKey in a UTXO entry")
    return version.to_bytes(2, "big").hex() + script.lower()
