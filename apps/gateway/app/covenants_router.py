"""Gateway covenant API (KCOS-17, Wave 2 PR 2): /v1/covenants/*, KAS-only on kaspa:testnet-10.

A Redis-backed registry for three covenant-bound KAS products. The gateway is a registry and verifier; it never holds
keys and never moves funds. Settlement and spending conditions are enforced on-chain by the covenant scripts.

- Streaming vaults: a buyer funds a vault for a seller and signs strictly monotonic batch vouchers.
- KasRelay node staking vaults: a node locks a stake; anyone can submit an equivocation proof (two different signed
  payloads for one epoch) to mark the vault slashable.
- Compute credit vouchers: transferable hop by hop to sub-agents and redeemed once by the current holder.

Every endpoint is testnet-10 only (any other network answers 403 "covenants_testnet_only"; mainnet is never enabled)
and answers Cache-Control: no-store. State endpoints fail closed with 503 when Redis is unavailable.

Decoupling: the four verification helpers and get_covenant_params() come from 02's app.covenants when it is importable
and its signatures match; otherwise a pure-Python shim with the exact same tagged-hash digests and BIP-340 Schnorr
verification (app.bip340) is used, so this router works and is tested before 02's module lands (COVENANTS_SOURCE).

Digests are BIP-340 tagged hashes SHA256(TH || TH || 0x02 || ...) with TH = SHA256(tag); integers are u64 little-endian
and keys, covenant ids and hashes are raw 32-byte values:
- KasGate-Streaming-Vault-v1: cov_id, sequence, batch_calls, settled_sompi (signed by the buyer)
- KasGate-Node-Stake-Equivocation-v1: cov_id, epoch_hash, payload (each payload signed by the node)
- KasGate-Compute-Voucher-Transfer-v1: cov_id, hop (the new hop), from_pubkey, to_pubkey (signed by the current holder)
- KasGate-Compute-Voucher-v1: cov_id, hop (the current hop), holder_pubkey, seller_pubkey, amount_sompi (redemption,
  signed by the current holder)
Registration digests (this module; signed by buyer, node and issuer respectively) use their own tags and bind every
registered parameter, see registration_digest_*.
"""

import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import re
import secrets
import struct
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal, Protocol, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError, WatchError

from app.bip340 import tagged_hash, verify_schnorr
from app.config import get_settings
from app.deps import get_redis
from app.security import RateLimit, RateLimited, limit_by_ip

logger = logging.getLogger("kasgate.covenants")

COVENANTS_NETWORK: Final = "kaspa:testnet-10"
DIGEST_VERSION: Final = b"\x02"
U64_MAX: Final = 2**64 - 1

MIN_STREAMING_CAPACITY_SOMPI: Final = 500_000_000
MIN_STAKE_SOMPI: Final = 1_000_000_000
MIN_UNBOND_AGE_DAA: Final = 36_000
STREAMING_TIMEOUT_AGE_DAA: Final = 864_000
MIN_OUT_SOMPI: Final = 20_000_000
MIN_VOUCHER_SOMPI: Final = MIN_OUT_SOMPI
VOUCHER_MODEL: Final = "covenant-bound-kas"
MAX_TRANSFER_HOPS: Final = 64

MAX_BODY_BYTES: Final = 16_384
LOCK_TTL_SECONDS: Final = 30
LIST_LIMIT_DEFAULT: Final = 50
LIST_LIMIT_MAX: Final = 200
LIST_OFFSET_MAX: Final = 100_000
NO_STORE: Final = {"Cache-Control": "no-store"}

TAG_STREAMING_VAULT: Final = "KasGate-Streaming-Vault-v1"
TAG_EQUIVOCATION: Final = "KasGate-Node-Stake-Equivocation-v1"
TAG_VOUCHER_TRANSFER: Final = "KasGate-Compute-Voucher-Transfer-v1"
TAG_VOUCHER: Final = "KasGate-Compute-Voucher-v1"
TAG_REGISTER_STREAMING: Final = "KasGate-Streaming-Vault-Register-v1"
TAG_REGISTER_STAKING: Final = "KasGate-Node-Stake-Register-v1"
TAG_ISSUE_VOUCHER: Final = "KasGate-Compute-Voucher-Issue-v1"

KEY_PREFIX: Final = "kasgate:cov:"
STREAMING_PREFIX: Final = f"{KEY_PREFIX}streaming:"
STAKING_PREFIX: Final = f"{KEY_PREFIX}staking:"
VOUCHER_PREFIX: Final = f"{KEY_PREFIX}voucher:"
COVENANT_ID_PREFIX: Final = f"{KEY_PREFIX}covenant-id:"
LOCK_PREFIX: Final = f"{KEY_PREFIX}lock:"
STAKING_INDEX_ALL: Final = f"{KEY_PREFIX}staking-index:all"
STAKING_INDEX_ACTIVE: Final = f"{KEY_PREFIX}staking-index:active"
STAKING_INDEX_SLASHABLE: Final = f"{KEY_PREFIX}staking-index:slashable"

_STREAMING_ID_RE: Final = re.compile(r"^cvs_[0-9a-f]{32}$")
_STAKING_ID_RE: Final = re.compile(r"^cvk_[0-9a-f]{32}$")
_VOUCHER_ID_RE: Final = re.compile(r"^cvv_[0-9a-f]{32}$")
_SLUG_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_SECP256K1_P: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F

RATE_LIMIT_COVENANTS: Final = RateLimit("covenants", "rl_unpaid_proxy_per_minute", 60)

_RELEASE_LUA: Final = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end"
)

# ---------------------------------------------------------------- digests (the exact tags shared with 02)


def _u64(value: int) -> bytes:
    return struct.pack("<Q", value)


def _digest(tag: str, *parts: bytes) -> bytes:
    return tagged_hash(tag, DIGEST_VERSION + b"".join(parts))


def streaming_batch_digest(covenant_id: bytes, sequence: int, batch_calls: int, settled_sompi: int) -> bytes:
    return _digest(TAG_STREAMING_VAULT, covenant_id, _u64(sequence), _u64(batch_calls), _u64(settled_sompi))


def equivocation_digest(covenant_id: bytes, epoch_hash: bytes, payload: bytes) -> bytes:
    return _digest(TAG_EQUIVOCATION, covenant_id, epoch_hash, payload)


def voucher_transfer_digest(covenant_id: bytes, hop: int, from_pubkey: bytes, to_pubkey: bytes) -> bytes:
    return _digest(TAG_VOUCHER_TRANSFER, covenant_id, _u64(hop), from_pubkey, to_pubkey)


def voucher_redemption_digest(
    covenant_id: bytes, hop: int, holder_pubkey: bytes, seller_pubkey: bytes, amount_sompi: int
) -> bytes:
    return _digest(TAG_VOUCHER, covenant_id, _u64(hop), holder_pubkey, seller_pubkey, _u64(amount_sompi))


def registration_digest_streaming(
    covenant_id: bytes, buyer_pubkey: bytes, seller_pubkey: bytes, capacity_sompi: int
) -> bytes:
    return _digest(TAG_REGISTER_STREAMING, covenant_id, buyer_pubkey, seller_pubkey, _u64(capacity_sompi))


def registration_digest_staking(
    covenant_id: bytes, node_pubkey: bytes, node_slug: str, stake_sompi: int, unbond_age_daa: int
) -> bytes:
    slug = node_slug.encode("utf-8")
    return _digest(
        TAG_REGISTER_STAKING, covenant_id, node_pubkey, _u64(stake_sompi), _u64(unbond_age_daa), _u64(len(slug)), slug
    )


def registration_digest_voucher(
    covenant_id: bytes, issuer_pubkey: bytes, holder_pubkey: bytes, amount_sompi: int, expiry_age_daa: int
) -> bytes:
    return _digest(
        TAG_ISSUE_VOUCHER, covenant_id, issuer_pubkey, holder_pubkey, _u64(amount_sompi), _u64(expiry_age_daa)
    )


# ---------------------------------------------------------------- verification helpers: app.covenants or the shim


class VerifyStreamingBatchVoucher(Protocol):
    def __call__(
        self,
        *,
        covenant_id: bytes,
        sequence: int,
        batch_calls: int,
        settled_sompi: int,
        buyer_pubkey: bytes,
        signature: bytes,
    ) -> bool: ...


class VerifyEquivocationProof(Protocol):
    def __call__(
        self,
        *,
        covenant_id: bytes,
        epoch_hash: bytes,
        payload_a: bytes,
        payload_b: bytes,
        sig_a: bytes,
        sig_b: bytes,
        node_pubkey: bytes,
    ) -> bool: ...


class VerifyVoucherTransfer(Protocol):
    def __call__(
        self, *, covenant_id: bytes, hop: int, from_pubkey: bytes, to_pubkey: bytes, signature: bytes
    ) -> bool: ...


class VerifyVoucherRedemption(Protocol):
    def __call__(
        self,
        *,
        covenant_id: bytes,
        hop: int,
        holder_pubkey: bytes,
        seller_pubkey: bytes,
        amount_sompi: int,
        signature: bytes,
    ) -> bool: ...


def shim_verify_streaming_batch_voucher(
    *, covenant_id: bytes, sequence: int, batch_calls: int, settled_sompi: int, buyer_pubkey: bytes, signature: bytes
) -> bool:
    digest = streaming_batch_digest(covenant_id, sequence, batch_calls, settled_sompi)
    return verify_schnorr(digest, buyer_pubkey, signature)


def shim_verify_equivocation_proof(
    *,
    covenant_id: bytes,
    epoch_hash: bytes,
    payload_a: bytes,
    payload_b: bytes,
    sig_a: bytes,
    sig_b: bytes,
    node_pubkey: bytes,
) -> bool:
    """Two different payloads for one epoch, both signed by the node: the node equivocated."""
    if payload_a == payload_b:
        return False
    return verify_schnorr(
        equivocation_digest(covenant_id, epoch_hash, payload_a), node_pubkey, sig_a
    ) and verify_schnorr(equivocation_digest(covenant_id, epoch_hash, payload_b), node_pubkey, sig_b)


def shim_verify_voucher_transfer(
    *, covenant_id: bytes, hop: int, from_pubkey: bytes, to_pubkey: bytes, signature: bytes
) -> bool:
    return verify_schnorr(voucher_transfer_digest(covenant_id, hop, from_pubkey, to_pubkey), from_pubkey, signature)


def shim_verify_voucher_redemption(
    *, covenant_id: bytes, hop: int, holder_pubkey: bytes, seller_pubkey: bytes, amount_sompi: int, signature: bytes
) -> bool:
    digest = voucher_redemption_digest(covenant_id, hop, holder_pubkey, seller_pubkey, amount_sompi)
    return verify_schnorr(digest, holder_pubkey, signature)


def shim_get_covenant_params() -> dict[str, Any]:
    return {"source": "shim", "contract_shas": {}}


# The keyword names every app.covenants helper must accept for the dynamic import to be used.
_EXPECTED_PARAMETERS: Final[dict[str, tuple[str, ...]]] = {
    "verify_streaming_batch_voucher": (
        "covenant_id",
        "sequence",
        "batch_calls",
        "settled_sompi",
        "buyer_pubkey",
        "signature",
    ),
    "verify_equivocation_proof": (
        "covenant_id",
        "epoch_hash",
        "payload_a",
        "payload_b",
        "sig_a",
        "sig_b",
        "node_pubkey",
    ),
    "verify_voucher_transfer": ("covenant_id", "hop", "from_pubkey", "to_pubkey", "signature"),
    "verify_voucher_redemption": (
        "covenant_id",
        "hop",
        "holder_pubkey",
        "seller_pubkey",
        "amount_sompi",
        "signature",
    ),
    "get_covenant_params": (),
}


@dataclass(frozen=True)
class CovenantsApi:
    source: Literal["app.covenants", "shim"]
    verify_streaming_batch_voucher: VerifyStreamingBatchVoucher
    verify_equivocation_proof: VerifyEquivocationProof
    verify_voucher_transfer: VerifyVoucherTransfer
    verify_voucher_redemption: VerifyVoucherRedemption
    get_covenant_params: Callable[[], Mapping[str, Any]]


def _shim_api() -> CovenantsApi:
    return CovenantsApi(
        source="shim",
        verify_streaming_batch_voucher=shim_verify_streaming_batch_voucher,
        verify_equivocation_proof=shim_verify_equivocation_proof,
        verify_voucher_transfer=shim_verify_voucher_transfer,
        verify_voucher_redemption=shim_verify_voucher_redemption,
        get_covenant_params=shim_get_covenant_params,
    )


def _signature_mismatches(module: Any) -> list[str]:
    problems: list[str] = []
    for name, expected in _EXPECTED_PARAMETERS.items():
        function = getattr(module, name, None)
        if not callable(function):
            problems.append(f"{name}: missing")
            continue
        try:
            parameters = inspect.signature(function).parameters
        except (TypeError, ValueError):
            problems.append(f"{name}: no signature")
            continue
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            continue
        missing = [
            p for p in expected if p not in parameters or parameters[p].kind is inspect.Parameter.POSITIONAL_ONLY
        ]
        if missing:
            problems.append(f"{name}: missing keyword parameters {missing}")
    return problems


def load_covenants() -> CovenantsApi:
    """02's app.covenants when it is importable with matching keyword signatures, else the local shim."""
    try:
        module = importlib.import_module("app.covenants")
    except ModuleNotFoundError as exc:
        if exc.name != "app.covenants":
            raise
        return _shim_api()
    problems = _signature_mismatches(module)
    if problems:
        logger.warning("app.covenants does not match the covenant router contract; using the shim: %s", problems)
        return _shim_api()
    return CovenantsApi(
        source="app.covenants",
        verify_streaming_batch_voucher=module.verify_streaming_batch_voucher,
        verify_equivocation_proof=module.verify_equivocation_proof,
        verify_voucher_transfer=module.verify_voucher_transfer,
        verify_voucher_redemption=module.verify_voucher_redemption,
        get_covenant_params=module.get_covenant_params,
    )


COVENANTS: Final = load_covenants()
COVENANTS_SOURCE: Final = COVENANTS.source


# ---------------------------------------------------------------- dependencies (overridable in tests)


def get_covenants_network() -> str:
    return get_settings().kaspa_network


def get_covenants_api() -> CovenantsApi:
    return COVENANTS


# ---------------------------------------------------------------- errors and the route class


class CovenantApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code, content={"error": self.code, "message": self.message}, headers=NO_STORE
        )


class CovenantRoute(APIRoute):
    """Shared error shape {"error", "message"}, Redis failures as 503 and Cache-Control: no-store on every response."""

    def get_route_handler(self) -> Callable[[Request], Any]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            response: Response
            try:
                response = await original(request)
            except CovenantApiError as exc:
                response = exc.response()
            except RateLimited as exc:
                response = exc.response()
            except HTTPException as exc:
                code = "service_unavailable" if exc.status_code >= 500 else "http_error"
                response = JSONResponse(
                    status_code=exc.status_code,
                    content={"error": code, "message": str(exc.detail)},
                    headers=exc.headers,
                )
            except RedisError:
                logger.warning("covenant state store unavailable", exc_info=True)
                response = CovenantApiError(
                    503, "redis_unavailable", "covenant state is temporarily unavailable"
                ).response()
            response.headers["Cache-Control"] = "no-store"
            return response

        return handler


async def require_testnet(network: Annotated[str, Depends(get_covenants_network)]) -> None:
    if network != COVENANTS_NETWORK:
        raise CovenantApiError(
            403, "covenants_testnet_only", "KasGate covenants are available on kaspa:testnet-10 only"
        )


router = APIRouter(
    prefix="/v1/covenants",
    tags=["covenants"],
    route_class=CovenantRoute,
    dependencies=[Depends(require_testnet)],
)
write_limit = Depends(limit_by_ip(RATE_LIMIT_COVENANTS))

# ---------------------------------------------------------------- request models


def _hex_check(nbytes: int, *, point: bool = False) -> Callable[[str], str]:
    pattern = re.compile(f"^[0-9a-fA-F]{{{nbytes * 2}}}$")

    def check(value: str) -> str:
        if not pattern.fullmatch(value):
            raise ValueError(f"must be {nbytes} bytes of hex")
        lowered = value.lower()
        if point and not is_xonly_point(int(lowered, 16)):
            raise ValueError("must be a valid x-only secp256k1 public key")
        return lowered

    return check


def is_xonly_point(x: int) -> bool:
    """True when x is the x coordinate of a secp256k1 point (so the BIP-340 key can be lifted)."""
    if not 0 < x < _SECP256K1_P:
        return False
    y_squared = (pow(x, 3, _SECP256K1_P) + 7) % _SECP256K1_P
    return pow(y_squared, (_SECP256K1_P - 1) // 2, _SECP256K1_P) == 1


PubkeyHex = Annotated[str, AfterValidator(_hex_check(32, point=True))]
Hash32Hex = Annotated[str, AfterValidator(_hex_check(32))]
SigHex = Annotated[str, AfterValidator(_hex_check(64))]
U64 = Annotated[int, Field(strict=True, ge=0, le=U64_MAX)]
PositiveU64 = Annotated[int, Field(strict=True, ge=1, le=U64_MAX)]
Slug = Annotated[str, Field(min_length=1, max_length=64, pattern=_SLUG_RE.pattern)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StreamingRegisterRequest(_Request):
    buyer_pubkey: PubkeyHex
    seller_pubkey: PubkeyHex
    covenant_id: Hash32Hex
    capacity_sompi: U64
    buyer_sig: SigHex


class StreamingBatchRequest(_Request):
    sequence: PositiveU64
    batch_calls: PositiveU64
    settled_sompi: U64
    voucher_sig: SigHex


class StakingRegisterRequest(_Request):
    node_pubkey: PubkeyHex
    node_slug: Slug
    covenant_id: Hash32Hex
    stake_sompi: U64
    unbond_age_daa: U64
    node_sig: SigHex


class SlashProofRequest(_Request):
    epoch_hash: Hash32Hex
    payload_a: Hash32Hex
    payload_b: Hash32Hex
    sig_a: SigHex
    sig_b: SigHex


class VoucherIssueRequest(_Request):
    issuer_pubkey: PubkeyHex
    holder_pubkey: PubkeyHex
    covenant_id: Hash32Hex
    amount_sompi: U64
    expiry_age_daa: PositiveU64
    issuer_sig: SigHex


class VoucherTransferRequest(_Request):
    to_pubkey: PubkeyHex
    hop: U64
    holder_sig: SigHex


class VoucherRedeemRequest(_Request):
    seller_pubkey: PubkeyHex
    amount_sompi: U64
    holder_sig: SigHex


# ---------------------------------------------------------------- stored state


class _State(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StreamingVault(_State):
    vault_id: str
    network: Literal["kaspa:testnet-10"] = COVENANTS_NETWORK
    asset: Literal["KAS"] = "KAS"
    kind: Literal["streaming"] = "streaming"
    status: Literal["active"] = "active"
    covenant_id: str
    buyer_pubkey: str
    seller_pubkey: str
    capacity_sompi: int
    buyer_sig: str
    last_sequence: int = 0
    last_batch_calls: int = 0
    last_settled_sompi: int = 0
    latest_voucher_sig: str | None = None
    timeout_age_daa: int = STREAMING_TIMEOUT_AGE_DAA
    created_at: str
    updated_at: str


class FraudProof(_State):
    verified: Literal[True] = True
    epoch_hash: str
    payload_a: str
    payload_b: str
    sig_a: str
    sig_b: str
    digest_a: str
    digest_b: str
    submitted_at: str


class StakingVault(_State):
    vault_id: str
    network: Literal["kaspa:testnet-10"] = COVENANTS_NETWORK
    asset: Literal["KAS"] = "KAS"
    kind: Literal["staking"] = "staking"
    status: Literal["active", "slashable"] = "active"
    covenant_id: str
    node_pubkey: str
    node_slug: str
    stake_sompi: int
    unbond_age_daa: int
    node_sig: str
    fraud_proof: FraudProof | None = None
    created_at: str
    updated_at: str


class TransferRecord(_State):
    hop: int
    from_pubkey: str
    to_pubkey: str
    holder_sig: str
    transferred_at: str


class Redemption(_State):
    hop: int
    holder_pubkey: str
    seller_pubkey: str
    amount_sompi: int
    holder_sig: str
    redeemed_at: str


class Voucher(_State):
    voucher_id: str
    network: Literal["kaspa:testnet-10"] = COVENANTS_NETWORK
    asset: Literal["KAS"] = "KAS"
    kind: Literal["voucher"] = "voucher"
    voucher_model: Literal["covenant-bound-kas"] = VOUCHER_MODEL
    status: Literal["active", "redeemed"] = "active"
    covenant_id: str
    issuer_pubkey: str
    holder_pubkey: str
    amount_sompi: int
    expiry_age_daa: int
    hop: int = 0
    issuer_sig: str
    transfer_chain: list[TransferRecord]
    redemption: Redemption | None = None
    created_at: str
    updated_at: str


# ---------------------------------------------------------------- body handling


def _summarize(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False, include_context=False)[:5]:
        loc = ".".join(str(part) for part in error["loc"])[:64] or "body"
        parts.append(f"{loc}: {error['msg']}")
    return "; ".join(parts)


def _too_large() -> CovenantApiError:
    return CovenantApiError(413, "payload_too_large", f"request body must be at most {MAX_BODY_BYTES} bytes")


async def _read_capped(request: Request) -> bytes:
    """The request body, streamed with a hard cap (chunked uploads without Content-Length included)."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise _too_large()
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > MAX_BODY_BYTES:
            raise _too_large()
    return bytes(buffer)


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite number")


async def parse_body[M: BaseModel](request: Request, model: type[M]) -> M:
    raw = await _read_capped(request)
    try:
        payload = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise CovenantApiError(400, "invalid_json", "request body is not valid JSON") from None
    if not isinstance(payload, dict):
        raise CovenantApiError(422, "invalid_request", "request body must be a JSON object")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise CovenantApiError(422, "invalid_request", _summarize(exc)) from None


# ---------------------------------------------------------------- redis helpers


def _text(value: object) -> str | None:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _score() -> float:
    return datetime.now(UTC).timestamp() * 1000


def _json(model: BaseModel, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=model.model_dump(mode="json"), headers=NO_STORE)


async def release_if_equal(redis: Redis, key: str, token: str) -> bool:
    """Delete key only while it still holds token: a Lua compare-and-delete, or WATCH/MULTI where Lua is unavailable."""
    try:
        deleted = await cast("Any", redis.eval(_RELEASE_LUA, 1, key, token))
        return bool(int(deleted))
    except ResponseError:
        pass  # scripting unavailable (for example fakeredis without lupa): use an optimistic transaction
    try:
        async with redis.pipeline(transaction=True) as pipe:
            await pipe.watch(key)
            if _text(await pipe.get(key)) != token:
                return False
            cast("Any", pipe).multi()
            pipe.delete(key)
            await pipe.execute()
            return True
    except WatchError:
        return False


@contextlib.asynccontextmanager
async def exclusive(redis: Redis, name: str) -> AsyncIterator[None]:
    """A short Redis lock (SET NX EX with a unique token); only the holder's token can release it."""
    key = f"{LOCK_PREFIX}{name}"
    token = secrets.token_hex(16)
    if not await redis.set(key, token, nx=True, ex=LOCK_TTL_SECONDS):
        raise CovenantApiError(409, "busy", "another update to this record is in progress; retry")
    try:
        yield
    finally:
        try:
            await release_if_equal(redis, key, token)
        except RedisError:
            logger.warning("could not release covenant lock %s", name)


async def _claim_covenant_id(redis: Redis, kind: str, covenant_id: str, record_id: str) -> str:
    key = f"{COVENANT_ID_PREFIX}{kind}:{covenant_id}"
    if not await redis.set(key, record_id, nx=True):
        raise CovenantApiError(409, "covenant_id_registered", "this covenant_id is already registered")
    return key


async def _unclaim(redis: Redis, key: str, record_id: str) -> None:
    try:
        await release_if_equal(redis, key, record_id)
    except RedisError:
        logger.warning("could not release covenant id claim %s", key)


async def _verify(function: Callable[..., bool], **kwargs: Any) -> bool:
    """Run a (CPU-bound, pure-Python) verifier off the event loop; any error is an invalid signature."""
    try:
        return (await asyncio.to_thread(function, **kwargs)) is True
    except Exception:
        logger.warning("covenant verifier raised; treating the signature as invalid", exc_info=True)
        return False


def _b(value: str) -> bytes:
    return bytes.fromhex(value)


def _bad_signature(what: str) -> CovenantApiError:
    return CovenantApiError(401, "invalid_signature", f"{what} signature does not verify")


async def _load[M: BaseModel](redis: Redis, key: str, model: type[M]) -> M | None:
    raw = _text(await redis.get(key))
    if raw is None:
        return None
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        logger.error("corrupt covenant record at %s", key)
        raise CovenantApiError(503, "state_unavailable", "stored record is unreadable") from None


def _not_found(what: str) -> CovenantApiError:
    return CovenantApiError(404, f"{what}_not_found", f"no such {what.replace('_', ' ')}")


def _valid_id(pattern: re.Pattern[str], value: str, what: str) -> None:
    if not pattern.fullmatch(value):
        raise _not_found(what)


# ---------------------------------------------------------------- params


def _contract_shas(api: CovenantsApi) -> dict[str, str]:
    try:
        raw = api.get_covenant_params()
    except Exception:
        logger.warning("get_covenant_params failed", exc_info=True)
        return {}
    shas = raw.get("contract_shas", raw.get("contracts")) if isinstance(raw, Mapping) else None
    if not isinstance(shas, Mapping):
        return {}
    return {
        str(name)[:64]: sha.lower()
        for name, sha in shas.items()
        if isinstance(sha, str) and _SHA256_RE.fullmatch(sha.lower())
    }


@router.get("/params")
async def covenant_params(api: Annotated[CovenantsApi, Depends(get_covenants_api)]) -> JSONResponse:
    return JSONResponse(
        content={
            "network": COVENANTS_NETWORK,
            "mainnet_enabled": False,
            "asset": "KAS",
            "min_stake_sompi": MIN_STAKE_SOMPI,
            "unbond_age_daa": MIN_UNBOND_AGE_DAA,
            "streaming_timeout_age_daa": STREAMING_TIMEOUT_AGE_DAA,
            "min_out_sompi": MIN_OUT_SOMPI,
            "min_streaming_capacity_sompi": MIN_STREAMING_CAPACITY_SOMPI,
            "min_voucher_sompi": MIN_VOUCHER_SOMPI,
            "max_voucher_hops": MAX_TRANSFER_HOPS,
            "voucher_model": VOUCHER_MODEL,
            "digest_version": DIGEST_VERSION[0],
            "domain_tags": {
                "streaming_batch": TAG_STREAMING_VAULT,
                "equivocation": TAG_EQUIVOCATION,
                "voucher_transfer": TAG_VOUCHER_TRANSFER,
                "voucher_redemption": TAG_VOUCHER,
                "register_streaming": TAG_REGISTER_STREAMING,
                "register_staking": TAG_REGISTER_STAKING,
                "issue_voucher": TAG_ISSUE_VOUCHER,
            },
            "contracts": {"source": api.source, "sha256": _contract_shas(api)},
        },
        headers=NO_STORE,
    )


# ---------------------------------------------------------------- streaming vaults


@router.post("/streaming/register", status_code=201, dependencies=[write_limit])
async def streaming_register(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    body = await parse_body(request, StreamingRegisterRequest)
    if body.capacity_sompi < MIN_STREAMING_CAPACITY_SOMPI:
        raise CovenantApiError(
            422, "capacity_too_low", f"capacity_sompi must be at least {MIN_STREAMING_CAPACITY_SOMPI}"
        )
    if body.buyer_pubkey == body.seller_pubkey:
        raise CovenantApiError(422, "invalid_request", "buyer_pubkey and seller_pubkey must differ")
    digest = registration_digest_streaming(
        _b(body.covenant_id), _b(body.buyer_pubkey), _b(body.seller_pubkey), body.capacity_sompi
    )
    if not await _verify(
        verify_schnorr, message=digest, public_key=_b(body.buyer_pubkey), signature=_b(body.buyer_sig)
    ):
        raise _bad_signature("buyer_sig registration")
    vault_id = f"cvs_{secrets.token_hex(16)}"
    claim = await _claim_covenant_id(redis, "streaming", body.covenant_id, vault_id)
    now = _now()
    vault = StreamingVault(
        vault_id=vault_id,
        covenant_id=body.covenant_id,
        buyer_pubkey=body.buyer_pubkey,
        seller_pubkey=body.seller_pubkey,
        capacity_sompi=body.capacity_sompi,
        buyer_sig=body.buyer_sig,
        created_at=now,
        updated_at=now,
    )
    try:
        await redis.set(f"{STREAMING_PREFIX}{vault_id}", vault.model_dump_json())
    except RedisError:
        await _unclaim(redis, claim, vault_id)
        raise
    return _json(vault, 201)


@router.post("/streaming/{vault_id}/batch", dependencies=[write_limit])
async def streaming_batch(
    vault_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    api: Annotated[CovenantsApi, Depends(get_covenants_api)],
) -> JSONResponse:
    _valid_id(_STREAMING_ID_RE, vault_id, "vault")
    body = await parse_body(request, StreamingBatchRequest)
    key = f"{STREAMING_PREFIX}{vault_id}"
    vault = await _load(redis, key, StreamingVault)
    if vault is None:
        raise _not_found("vault")
    _check_batch(vault, body)
    # buyer_pubkey and covenant_id never change, so the signature is checked before the lock is taken.
    if not await _verify(
        api.verify_streaming_batch_voucher,
        covenant_id=_b(vault.covenant_id),
        sequence=body.sequence,
        batch_calls=body.batch_calls,
        settled_sompi=body.settled_sompi,
        buyer_pubkey=_b(vault.buyer_pubkey),
        signature=_b(body.voucher_sig),
    ):
        raise _bad_signature("voucher")
    async with exclusive(redis, f"streaming:{vault_id}"):
        fresh = await _load(redis, key, StreamingVault)
        if fresh is None:
            raise _not_found("vault")
        _check_batch(fresh, body)
        fresh.last_sequence = body.sequence
        fresh.last_batch_calls = body.batch_calls
        fresh.last_settled_sompi = body.settled_sompi
        fresh.latest_voucher_sig = body.voucher_sig
        fresh.updated_at = _now()
        await redis.set(key, fresh.model_dump_json())
    return _json(fresh)


def _check_batch(vault: StreamingVault, body: StreamingBatchRequest) -> None:
    if body.settled_sompi > vault.capacity_sompi:
        raise CovenantApiError(409, "over_capacity", "settled_sompi exceeds the vault capacity")
    if body.sequence <= vault.last_sequence:
        raise CovenantApiError(409, "sequence_not_increasing", "sequence must be greater than the last sequence")
    if body.settled_sompi < vault.last_settled_sompi:
        raise CovenantApiError(409, "settled_regression", "settled_sompi must not decrease")
    if body.batch_calls < vault.last_batch_calls:
        raise CovenantApiError(409, "batch_calls_regression", "batch_calls must not decrease")


@router.get("/streaming/{vault_id}")
async def streaming_get(vault_id: str, redis: Annotated[Redis, Depends(get_redis)]) -> JSONResponse:
    _valid_id(_STREAMING_ID_RE, vault_id, "vault")
    vault = await _load(redis, f"{STREAMING_PREFIX}{vault_id}", StreamingVault)
    if vault is None:
        raise _not_found("vault")
    return _json(vault)


# ---------------------------------------------------------------- KasRelay node staking vaults


@router.post("/staking/register", status_code=201, dependencies=[write_limit])
async def staking_register(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    body = await parse_body(request, StakingRegisterRequest)
    if body.stake_sompi < MIN_STAKE_SOMPI:
        raise CovenantApiError(422, "stake_too_low", f"stake_sompi must be at least {MIN_STAKE_SOMPI}")
    if body.unbond_age_daa < MIN_UNBOND_AGE_DAA:
        raise CovenantApiError(422, "unbond_age_too_low", f"unbond_age_daa must be at least {MIN_UNBOND_AGE_DAA}")
    digest = registration_digest_staking(
        _b(body.covenant_id), _b(body.node_pubkey), body.node_slug, body.stake_sompi, body.unbond_age_daa
    )
    if not await _verify(verify_schnorr, message=digest, public_key=_b(body.node_pubkey), signature=_b(body.node_sig)):
        raise _bad_signature("node_sig registration")
    vault_id = f"cvk_{secrets.token_hex(16)}"
    claim = await _claim_covenant_id(redis, "staking", body.covenant_id, vault_id)
    now = _now()
    vault = StakingVault(
        vault_id=vault_id,
        covenant_id=body.covenant_id,
        node_pubkey=body.node_pubkey,
        node_slug=body.node_slug,
        stake_sompi=body.stake_sompi,
        unbond_age_daa=body.unbond_age_daa,
        node_sig=body.node_sig,
        created_at=now,
        updated_at=now,
    )
    score = _score()
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(f"{STAKING_PREFIX}{vault_id}", vault.model_dump_json())
            pipe.zadd(STAKING_INDEX_ALL, {vault_id: score})
            pipe.zadd(STAKING_INDEX_ACTIVE, {vault_id: score})
            await pipe.execute()
    except RedisError:
        await _unclaim(redis, claim, vault_id)
        raise
    return _json(vault, 201)


@router.post("/staking/{vault_id}/slash-proof", dependencies=[write_limit])
async def staking_slash_proof(
    vault_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    api: Annotated[CovenantsApi, Depends(get_covenants_api)],
) -> JSONResponse:
    """Permissionless: anyone may submit two different payloads for one epoch that the node signed."""
    _valid_id(_STAKING_ID_RE, vault_id, "vault")
    body = await parse_body(request, SlashProofRequest)
    if body.payload_a == body.payload_b:
        raise CovenantApiError(422, "identical_payloads", "payload_a and payload_b must differ")
    key = f"{STAKING_PREFIX}{vault_id}"
    vault = await _load(redis, key, StakingVault)
    if vault is None:
        raise _not_found("vault")
    if vault.status != "active":
        raise CovenantApiError(409, "already_slashable", "this vault is already slashable")
    if not await _verify(
        api.verify_equivocation_proof,
        covenant_id=_b(vault.covenant_id),
        epoch_hash=_b(body.epoch_hash),
        payload_a=_b(body.payload_a),
        payload_b=_b(body.payload_b),
        sig_a=_b(body.sig_a),
        sig_b=_b(body.sig_b),
        node_pubkey=_b(vault.node_pubkey),
    ):
        raise _bad_signature("equivocation proof")
    async with exclusive(redis, f"staking:{vault_id}"):
        fresh = await _load(redis, key, StakingVault)
        if fresh is None:
            raise _not_found("vault")
        if fresh.status != "active":
            raise CovenantApiError(409, "already_slashable", "this vault is already slashable")
        covenant = _b(fresh.covenant_id)
        epoch = _b(body.epoch_hash)
        now = _now()
        fresh.status = "slashable"
        fresh.updated_at = now
        fresh.fraud_proof = FraudProof(
            epoch_hash=body.epoch_hash,
            payload_a=body.payload_a,
            payload_b=body.payload_b,
            sig_a=body.sig_a,
            sig_b=body.sig_b,
            digest_a=equivocation_digest(covenant, epoch, _b(body.payload_a)).hex(),
            digest_b=equivocation_digest(covenant, epoch, _b(body.payload_b)).hex(),
            submitted_at=now,
        )
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(key, fresh.model_dump_json())
            pipe.zrem(STAKING_INDEX_ACTIVE, vault_id)
            pipe.zadd(STAKING_INDEX_SLASHABLE, {vault_id: _score()})
            await pipe.execute()
    return _json(fresh)


def _query_int(request: Request, name: str, default: int, low: int, high: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 9 or not low <= int(raw) <= high:
        raise CovenantApiError(422, "invalid_request", f"{name} must be an integer from {low} to {high}")
    return int(raw)


@router.get("/staking")
async def staking_list(request: Request, redis: Annotated[Redis, Depends(get_redis)]) -> JSONResponse:
    status = request.query_params.get("status")
    if status not in (None, "active", "slashable"):
        raise CovenantApiError(422, "invalid_request", "status must be active or slashable")
    limit = _query_int(request, "limit", LIST_LIMIT_DEFAULT, 1, LIST_LIMIT_MAX)
    offset = _query_int(request, "offset", 0, 0, LIST_OFFSET_MAX)
    index = {None: STAKING_INDEX_ALL, "active": STAKING_INDEX_ACTIVE, "slashable": STAKING_INDEX_SLASHABLE}[status]
    total = int(await redis.zcard(index))
    members = await redis.zrevrange(index, offset, offset + limit - 1)
    ids = [text for member in members if (text := _text(member)) is not None]
    vaults: list[dict[str, Any]] = []
    if ids:
        for raw in await redis.mget([f"{STAKING_PREFIX}{i}" for i in ids]):
            text = _text(raw)
            if text is None:
                continue
            try:
                vaults.append(StakingVault.model_validate_json(text).model_dump(mode="json"))
            except ValidationError:
                logger.error("corrupt staking record skipped in listing")
    return JSONResponse(
        content={"vaults": vaults, "total": total, "limit": limit, "offset": offset, "status": status},
        headers=NO_STORE,
    )


@router.get("/staking/{vault_id}")
async def staking_get(vault_id: str, redis: Annotated[Redis, Depends(get_redis)]) -> JSONResponse:
    _valid_id(_STAKING_ID_RE, vault_id, "vault")
    vault = await _load(redis, f"{STAKING_PREFIX}{vault_id}", StakingVault)
    if vault is None:
        raise _not_found("vault")
    return _json(vault)


# ---------------------------------------------------------------- compute credit vouchers


@router.post("/vouchers/issue", status_code=201, dependencies=[write_limit])
async def voucher_issue(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    body = await parse_body(request, VoucherIssueRequest)
    if body.amount_sompi < MIN_VOUCHER_SOMPI:
        raise CovenantApiError(422, "amount_too_low", f"amount_sompi must be at least {MIN_VOUCHER_SOMPI}")
    digest = registration_digest_voucher(
        _b(body.covenant_id), _b(body.issuer_pubkey), _b(body.holder_pubkey), body.amount_sompi, body.expiry_age_daa
    )
    if not await _verify(
        verify_schnorr, message=digest, public_key=_b(body.issuer_pubkey), signature=_b(body.issuer_sig)
    ):
        raise _bad_signature("issuer_sig registration")
    voucher_id = f"cvv_{secrets.token_hex(16)}"
    claim = await _claim_covenant_id(redis, "voucher", body.covenant_id, voucher_id)
    now = _now()
    voucher = Voucher(
        voucher_id=voucher_id,
        covenant_id=body.covenant_id,
        issuer_pubkey=body.issuer_pubkey,
        holder_pubkey=body.holder_pubkey,
        amount_sompi=body.amount_sompi,
        expiry_age_daa=body.expiry_age_daa,
        issuer_sig=body.issuer_sig,
        transfer_chain=[],
        created_at=now,
        updated_at=now,
    )
    try:
        await redis.set(f"{VOUCHER_PREFIX}{voucher_id}", voucher.model_dump_json())
    except RedisError:
        await _unclaim(redis, claim, voucher_id)
        raise
    return _json(voucher, 201)


@router.post("/vouchers/{voucher_id}/transfer", dependencies=[write_limit])
async def voucher_transfer(
    voucher_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    api: Annotated[CovenantsApi, Depends(get_covenants_api)],
) -> JSONResponse:
    _valid_id(_VOUCHER_ID_RE, voucher_id, "voucher")
    body = await parse_body(request, VoucherTransferRequest)
    key = f"{VOUCHER_PREFIX}{voucher_id}"
    async with exclusive(redis, f"voucher:{voucher_id}"):
        voucher = await _load(redis, key, Voucher)
        if voucher is None:
            raise _not_found("voucher")
        if voucher.status != "active":
            raise CovenantApiError(409, "voucher_not_active", f"voucher is {voucher.status}")
        if body.hop != voucher.hop + 1:
            raise CovenantApiError(409, "hop_mismatch", f"hop must be {voucher.hop + 1}")
        if voucher.hop + 1 > MAX_TRANSFER_HOPS:
            raise CovenantApiError(
                409, "max_hops_reached", f"a voucher can be transferred at most {MAX_TRANSFER_HOPS} times"
            )
        if body.to_pubkey == voucher.holder_pubkey:
            raise CovenantApiError(422, "self_transfer", "to_pubkey must differ from the current holder")
        if not await _verify(
            api.verify_voucher_transfer,
            covenant_id=_b(voucher.covenant_id),
            hop=body.hop,
            from_pubkey=_b(voucher.holder_pubkey),
            to_pubkey=_b(body.to_pubkey),
            signature=_b(body.holder_sig),
        ):
            raise _bad_signature("holder")
        voucher.transfer_chain.append(
            TransferRecord(
                hop=body.hop,
                from_pubkey=voucher.holder_pubkey,
                to_pubkey=body.to_pubkey,
                holder_sig=body.holder_sig,
                transferred_at=_now(),
            )
        )
        voucher.holder_pubkey = body.to_pubkey
        voucher.hop = body.hop
        voucher.updated_at = _now()
        await redis.set(key, voucher.model_dump_json())
    return _json(voucher)


@router.post("/vouchers/{voucher_id}/redeem", dependencies=[write_limit])
async def voucher_redeem(
    voucher_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    api: Annotated[CovenantsApi, Depends(get_covenants_api)],
) -> JSONResponse:
    """The current holder (the issuer's holder or any sub-agent it was transferred to) redeems once, in full or less."""
    _valid_id(_VOUCHER_ID_RE, voucher_id, "voucher")
    body = await parse_body(request, VoucherRedeemRequest)
    key = f"{VOUCHER_PREFIX}{voucher_id}"
    async with exclusive(redis, f"voucher:{voucher_id}"):
        voucher = await _load(redis, key, Voucher)
        if voucher is None:
            raise _not_found("voucher")
        if voucher.status != "active":
            raise CovenantApiError(409, "voucher_not_active", f"voucher is {voucher.status}")
        if not 0 < body.amount_sompi <= voucher.amount_sompi:
            raise CovenantApiError(422, "invalid_amount", "amount_sompi must be above 0 and at most the voucher amount")
        if not await _verify(
            api.verify_voucher_redemption,
            covenant_id=_b(voucher.covenant_id),
            hop=voucher.hop,
            holder_pubkey=_b(voucher.holder_pubkey),
            seller_pubkey=_b(body.seller_pubkey),
            amount_sompi=body.amount_sompi,
            signature=_b(body.holder_sig),
        ):
            raise _bad_signature("holder")
        now = _now()
        voucher.status = "redeemed"
        voucher.redemption = Redemption(
            hop=voucher.hop,
            holder_pubkey=voucher.holder_pubkey,
            seller_pubkey=body.seller_pubkey,
            amount_sompi=body.amount_sompi,
            holder_sig=body.holder_sig,
            redeemed_at=now,
        )
        voucher.updated_at = now
        await redis.set(key, voucher.model_dump_json())
    return _json(voucher)


@router.get("/vouchers/{voucher_id}")
async def voucher_get(voucher_id: str, redis: Annotated[Redis, Depends(get_redis)]) -> JSONResponse:
    _valid_id(_VOUCHER_ID_RE, voucher_id, "voucher")
    voucher = await _load(redis, f"{VOUCHER_PREFIX}{voucher_id}", Voucher)
    if voucher is None:
        raise _not_found("voucher")
    return _json(voucher)
