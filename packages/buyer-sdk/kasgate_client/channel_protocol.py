"""kasgate-channels-v1 protocol pieces shared by the buyer and the merchant helper.

Networks: `testnet-10` (network byte 0x02, `kaspatest:` addresses) is the default. `mainnet` (network byte 0x01,
`kaspa:` addresses) is gated behind an explicit opt-in (`allow_mainnet=True`, or `KASGATE_ALLOW_MAINNET=1` for the
`kasgate-channel` CLI) until the mainnet cutover: without it every helper that resolves a network, verifies params or
compiles a covenant fails closed with `ChannelNetworkError`. The network byte is part of both the covenant constructor and
the voucher digest, so a voucher signed for one network never verifies against the other.

Built exactly to `docs/CONTRACTS.md` (channels-v1) and `/workspace/kasgate-channels-v1.md`:

* the pinned covenant source (`channel.sil`, sha256 `SOURCE_SHA256`) is bundled and compiled locally with the
  `kaspa==2.1.0` SilverScript compiler; constructor arguments are
  `(buyer, merchant, treasury_spk, network, timeout_daa, max_miner_fee_sompi)` with `network` 0x02 (testnet-10) or
  0x01 (mainnet, opt-in);
* voucher digest = ``SHA256(TAG_HASH || TAG_HASH || network || covenant_id || u64le(sequence) || u64le(settled))``
  with ``TAG_HASH = SHA256("KasGate-Channel-Voucher-v1")``, signed with BIP-340 by the buyer key; `settled` is at most
  ``MAX_FEE_BASE_SOMPI`` (so ``settled * 15 + 999`` fits int64 in either covenant) and `covenant_id` is never all zero;
* the voucher header is unpadded base64url of the JCS (sorted keys, no whitespace) JSON
  ``{covenant_id, sequence, settled_sompi, sig}``;
* close fee = ``max(ceil(settled * 10 / 1000), 20_000_000)`` (1.0 %, the GateKeeper rate); a close needs
  ``settled - fee >= 20_000_000``. Channels opened on the earlier 1.5 % covenant (`channel_v1_150bps.sil`, sha256
  `LEGACY_SOURCE_SHA256`) keep closing at ``max(ceil(settled * 15 / 1000), 20_000_000)``: the SDK picks the covenant
  source and fee rate from the channel's `source_sha256` (buyer records) or by matching its script public key (merchant
  close), so those channels refund and close exactly as before.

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
    "239012b18f9a2ff97dcc2a2a677ed750dd55cc56ab27d57d074c850969e49338"
)
# The earlier 1.5 % covenant: no new channel opens on it, but channels already funded on it close at 150 bps.
LEGACY_SOURCE_PATH: Final = Path(__file__).with_name("channel_v1_150bps.sil")
LEGACY_SOURCE_SHA256: Final = (
    "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
)
CLOSE_FEE_BPS: Final = 100
LEGACY_CLOSE_FEE_BPS: Final = 150
CLOSE_FEE_BPS_BY_SOURCE: Final[dict[str, int]] = {
    SOURCE_SHA256: CLOSE_FEE_BPS,
    LEGACY_SOURCE_SHA256: LEGACY_CLOSE_FEE_BPS,
}
_SOURCE_PATH_BY_SHA256: Final[dict[str, Path]] = {
    SOURCE_SHA256: SOURCE_PATH,
    LEGACY_SOURCE_SHA256: LEGACY_SOURCE_PATH,
}
COMPILER_VERSION: Final = (
    "kaspa==2.1.0 bundled SilverScript (byte-identical to silverc v1.0.2 @7eb0463)"
)
VOUCHER_TAG: Final = "KasGate-Channel-Voucher-v1"
OPEN_TAG: Final = "KasGate-Channel-Open-v1"
OPEN_DOMAIN: Final = "kasgate-channel-open-v1"
OPEN_NETWORK_LINE: Final = "testnet-10"  # the testnet-10 line; see `open_network_line`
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
# (2**63 - 1 - 999) // 15: the largest `settled` for which `settled * 15 + 999` fits int64 (== MAX_FEE_BASE of both
# channel covenants).
MAX_FEE_BASE_SOMPI: Final = (MAX_SCRIPT_INT - 999) // 15
ZERO_COVENANT_ID: Final = bytes(32)
MAX_VOUCHER_HEADER_CHARS: Final = 1024
CLOSE_DISPATCH_TAG: Final = bytes.fromhex("ecabfcc8")
REFUND_DISPATCH_TAG: Final = bytes.fromhex("17a2027b")

TESTNET_NAMES: Final = frozenset({"testnet-10", "kaspa:testnet-10"})
MAINNET_NAMES: Final = frozenset({"mainnet", "kaspa:mainnet"})

ChannelNetwork = Literal["testnet-10", "mainnet"]
NETWORK_BYTES: Final[dict[str, int]] = {
    "testnet-10": NETWORK_BYTE_TESTNET,
    "mainnet": NETWORK_BYTE_MAINNET,
}
ADDRESS_PREFIXES: Final[dict[str, str]] = {"testnet-10": "kaspatest", "mainnet": "kaspa"}
ADDRESS_NETWORK_TYPES: Final[dict[str, str]] = {"testnet-10": "testnet", "mainnet": "mainnet"}
MAINNET_OPT_IN_HINT: Final = (
    "mainnet channels require an explicit opt-in until the mainnet cutover "
    "(allow_mainnet=True, or KASGATE_ALLOW_MAINNET=1 for the kasgate-channel CLI)"
)

SLUG_RE: Final = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$"
)  # the gateway's SLUG_RE
_HEX32_RE: Final = re.compile(r"^[0-9a-f]{64}$")

Hex32 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
Sompi = Annotated[StrictInt, Field(ge=0, le=MAX_SCRIPT_INT)]
PositiveSompi = Annotated[StrictInt, Field(gt=0, le=MAX_SCRIPT_INT)]
PositiveSettledSompi = Annotated[StrictInt, Field(gt=0, le=MAX_FEE_BASE_SOMPI)]


def resolve_network(network: str, *, allow_mainnet: bool = False) -> ChannelNetwork:
    """The canonical channel network name (`testnet-10` or `mainnet`).

    Mainnet fails closed with `ChannelNetworkError` unless `allow_mainnet` is set; any other name is unsupported."""
    if network in MAINNET_NAMES:
        if not allow_mainnet:
            raise ChannelNetworkError(f"mainnet is refused: {MAINNET_OPT_IN_HINT}")
        return "mainnet"
    if network not in TESTNET_NAMES:
        raise ChannelNetworkError(
            f"unsupported network {network!r}; channels-v1 supports testnet-10 (and mainnet with opt-in)"
        )
    return "testnet-10"


def network_byte(network: str) -> int:
    """Covenant / voucher network byte of a canonical channel network (0x02 testnet-10, 0x01 mainnet)."""
    try:
        return NETWORK_BYTES[network]
    except KeyError:
        raise ChannelNetworkError(f"unsupported channel network {network!r}") from None


def open_network_line(network: str) -> str:
    """Second line of the signed channel-open message: the canonical network name."""
    if network not in NETWORK_BYTES:
        raise ChannelNetworkError(f"unsupported channel network {network!r}")
    return network


# ----------------------------------------------------------------------------------------------- models


class ChannelParams(BaseModel):
    """Response of `GET /v1/channels/params?slug=` (unknown fields ignored, listed fields required)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    network: ChannelNetwork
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
        network: ChannelNetwork = "testnet-10",
    ) -> ChannelOpenRequest:
        """The request with `buyer_sig` computed over exactly the fields it carries (including `merchant_pubkey`).

        `network` is the signed network line (the gateway only accepts the network it serves)."""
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
            network=network,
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


def close_fee_bps_of(params: ChannelParams) -> int:
    """Close fee rate of the covenant `params` pin: 100 bps (current) or 150 bps (the earlier 1.5 % covenant)."""
    try:
        return CLOSE_FEE_BPS_BY_SOURCE[params.source_sha256]
    except KeyError:
        raise ChannelProtocolError(
            "gateway source_sha256 differs from the pinned channel.sil"
        ) from None


def close_fee(settled_sompi: int, fee_bps: int = CLOSE_FEE_BPS) -> int:
    """Treasury fee of a close: max(ceil(settled * fee_bps / 10_000), 20_000_000), exact to the sompi.

    100 bps (default) for channels on the current covenant; pass `LEGACY_CLOSE_FEE_BPS` (150) for a channel opened on
    the earlier 1.5 % covenant."""
    if not 0 <= settled_sompi <= MAX_FEE_BASE_SOMPI:
        raise ChannelProtocolError("settled_sompi outside 0..MAX_FEE_BASE_SOMPI")
    if isinstance(fee_bps, bool) or fee_bps not in CLOSE_FEE_BPS_BY_SOURCE.values():
        raise ChannelProtocolError(f"close fee rate {fee_bps!r} bps is not a known covenant rate")
    return max(-(-settled_sompi * fee_bps // 10_000), FEE_FLOOR_SOMPI)


def closable(settled_sompi: int, fee_bps: int = CLOSE_FEE_BPS) -> bool:
    """The contract needs `settled - fee >= 0.2 KAS` (i.e. settled >= 0.4 KAS, at either rate)."""
    return (
        settled_sompi > 0
        and settled_sompi - close_fee(settled_sompi, fee_bps) >= MIN_OUTPUT_SOMPI
    )


def fits_capacity(
    settled_sompi: int, capacity_sompi: int, fee_bps: int = CLOSE_FEE_BPS
) -> bool:
    """The gateway's pay rule: `settled + fee(settled) + 0.2 KAS + max_miner_fee <= capacity`.

    A `settled` above `MAX_FEE_BASE_SOMPI` never fits: the covenant rejects it (int64 overflow guard)."""
    if settled_sompi > MAX_FEE_BASE_SOMPI:
        return False
    return (
        settled_sompi
        + close_fee(settled_sompi, fee_bps)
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
    if network_byte not in (NETWORK_BYTE_TESTNET, NETWORK_BYTE_MAINNET):
        raise ChannelNetworkError(f"unsupported channel network byte {network_byte:#04x}")
    tag_hash = hashlib.sha256(VOUCHER_TAG.encode("ascii")).digest()
    return hashlib.sha256(
        tag_hash
        + tag_hash
        + voucher_message(network_byte, covenant_id, sequence, settled_sompi)
    ).digest()


def verify_voucher(
    voucher: Voucher,
    buyer_pubkey_hex: str,
    *,
    network: str = "testnet-10",
    allow_mainnet: bool = False,
) -> bool:
    """True when `voucher.sig` is the buyer's BIP-340 signature of the voucher digest on `network`.

    The network byte is inside the digest, so a testnet-10 voucher never verifies against mainnet (and vice versa).
    Mainnet needs `allow_mainnet` (fails closed with `ChannelNetworkError` otherwise)."""
    from .receipt import schnorr_verify

    resolved = resolve_network(network, allow_mainnet=allow_mainnet)
    if _HEX32_RE.fullmatch(buyer_pubkey_hex) is None:
        raise ChannelProtocolError("buyer_pubkey must be 64 lowercase hex characters")
    digest = voucher_digest(
        bytes.fromhex(voucher.covenant_id),
        voucher.sequence,
        voucher.settled_sompi,
        network_byte(resolved),
    )
    return schnorr_verify(bytes.fromhex(buyer_pubkey_hex), digest, bytes.fromhex(voucher.sig))


def channel_open_message(
    slug: str,
    funding_txid: str,
    output_index: int,
    buyer_pubkey: str,
    capacity_sompi: int,
    merchant_pubkey: str | None = None,
    *,
    network: ChannelNetwork = "testnet-10",
) -> bytes:
    """Message signed by the buyer to register a channel (`POST /v1/channels` `buyer_sig`): eight lines joined by LF,
    no trailing LF: `kasgate-channel-open-v1`, the network (`testnet-10` or `mainnet`), slug, funding_txid, output_index (decimal), buyer_pubkey,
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
        open_network_line(network),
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
    *,
    network: ChannelNetwork = "testnet-10",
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
            network=network,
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


@lru_cache(maxsize=2)
def load_source(source_sha256: str = SOURCE_SHA256) -> str:
    """The bundled covenant source with this sha256: the current `channel.sil` (default) or the 1.5 % legacy one."""
    path = _SOURCE_PATH_BY_SHA256.get(source_sha256)
    if path is None:
        raise ChannelProtocolError(
            "gateway source_sha256 differs from the pinned channel.sil"
        )
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if digest != source_sha256:
        raise ChannelProtocolError(
            f"bundled {path.name} sha256 {digest} differs from the pinned {source_sha256}"
        )
    return raw.decode("utf-8")


def spk_bytes_of_address(address: str) -> bytes:
    spk = kaspa.pay_to_address_script(kaspa.Address(address))
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def verify_params(
    params: ChannelParams,
    *,
    expected_voucher_tag: str = VOUCHER_TAG,
    network: str | None = None,
    allow_mainnet: bool = False,
) -> None:
    """Refuse anything that differs from the pinned contract before a single sompi is committed.

    Mainnet params fail closed unless `allow_mainnet`; with `network` set the params must be for exactly that network
    (a client configured for one network never accepts params, and so never compiles a covenant, for the other)."""
    resolve_network(params.network, allow_mainnet=allow_mainnet)
    if network is not None and resolve_network(network, allow_mainnet=allow_mainnet) != params.network:
        raise ChannelNetworkError(
            f"gateway channel params are for {params.network}; this client is configured for {network}"
        )
    # The current covenant, or the pinned 1.5 % covenant for a channel opened on it (load_source refuses anything else).
    load_source(params.source_sha256)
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
    prefix = ADDRESS_PREFIXES[params.network]
    if not params.treasury_address.startswith(f"{prefix}:"):
        raise ChannelProtocolError(f"treasury_address is not a {prefix}: address")


@lru_cache(maxsize=256)
def _compile(
    buyer: bytes,
    merchant: bytes,
    treasury_spk: bytes,
    timeout_daa: int,
    max_miner_fee: int,
    network_byte_value: int = NETWORK_BYTE_TESTNET,
    source_sha256: str = SOURCE_SHA256,
) -> Any:
    from kaspa.experimental import silverscript

    constructor = [
        buyer,
        merchant,
        treasury_spk,
        bytes([network_byte_value]),
        timeout_daa,
        max_miner_fee,
    ]
    return silverscript.compile(load_source(source_sha256), constructor)


def compile_channel(
    params: ChannelParams, buyer_pubkey_hex: str, *, allow_mainnet: bool = False
) -> Any:
    """The compiled covenant for `(buyer, params)` on `params.network`; deterministic, cached. Mainnet needs `allow_mainnet`."""
    verify_params(params, allow_mainnet=allow_mainnet)
    try:
        return _compile(
            bytes.fromhex(buyer_pubkey_hex),
            bytes.fromhex(params.merchant_pubkey),
            spk_bytes_of_address(params.treasury_address),
            params.timeout_daa,
            params.max_miner_fee_sompi,
            network_byte(params.network),
            params.source_sha256,
        )
    except ChannelProtocolError:
        raise
    except Exception as exc:
        raise ChannelProtocolError(
            f"could not compile the channel covenant: {exc}"
        ) from exc


def redeem_script(
    params: ChannelParams, buyer_pubkey_hex: str, *, allow_mainnet: bool = False
) -> bytes:
    return bytes(
        compile_channel(params, buyer_pubkey_hex, allow_mainnet=allow_mainnet).bytecode
    )


def _bin(data: bytes) -> Any:
    """The kaspa SDK accepts `bytes` wherever its stubs say `Binary`."""
    return data


def p2sh_spk_object(redeem: bytes) -> kaspa.ScriptPublicKey:
    return kaspa.ScriptBuilder.from_script(
        _bin(redeem)
    ).create_pay_to_script_hash_script()


def spk_bytes(spk: Any) -> bytes:
    return int(spk.version).to_bytes(2, "big") + bytes.fromhex(str(spk.script))


def expected_script_public_key(
    params: ChannelParams, buyer_pubkey_hex: str, *, allow_mainnet: bool = False
) -> bytes:
    """P2SH script public key (u16 BE version || script) of the channel; the gateway requires an exact match."""
    return spk_bytes(
        p2sh_spk_object(
            redeem_script(params, buyer_pubkey_hex, allow_mainnet=allow_mainnet)
        )
    )


def channel_address(
    params: ChannelParams, buyer_pubkey_hex: str, *, allow_mainnet: bool = False
) -> str:
    """P2SH address of the channel (`kaspatest:p…` on testnet-10, `kaspa:p…` on mainnet)."""
    spk = p2sh_spk_object(
        redeem_script(params, buyer_pubkey_hex, allow_mainnet=allow_mainnet)
    )
    return str(
        kaspa.address_from_script_public_key(
            spk, ADDRESS_NETWORK_TYPES[params.network]
        ).to_string()
    )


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
