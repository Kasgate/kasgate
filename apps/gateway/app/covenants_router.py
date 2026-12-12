"""Gateway covenant API (KCOS-17, Wave 2 PR 2): /v1/covenants/*, KAS-only on kaspa:testnet-10.

A Redis-backed registry on top of 02's covenants v2 core (app.covenants, PR #98). The gateway is a registry and
verifier; it holds no keys and never builds, signs or submits a transaction. Settlement, unbonding and slashing are
enforced on-chain by the pinned SilverScript contracts.

- Streaming vaults: a buyer registers a vault for a seller and signs strictly monotonic batch vouchers.
- KasRelay node staking vaults: a node registers a stake paying the canonical TN10 slash destination; anyone can
  submit an equivocation proof (two different signed payloads for one epoch) to mark it slashable. Only stakes whose
  funding output was verified on-chain are listed.
- Compute credit vouchers: single delegation (holder -> one sub-agent, capped) and a single settling redemption by the
  one active redeemer (the sub-agent when delegated, otherwise the holder).

Every crypto and settlement rule comes from app.covenants (one source of truth): the verifiers are called with
network="kaspa:testnet-10" off the event loop, and a CovenantError is mapped to an HTTP status (bad_signature 401,
wrong_network 403, ordering conflicts 409, everything else 422). Any other exception is a real 500.

Every endpoint is testnet-10 only (403 "covenants_testnet_only"): Wave 4A parameterizes the router by network, but a
mainnet gateway is refused with the same 403 unless the explicit runtime opt-in is on (`covenants_mainnet_enabled` /
KASGATE_MAINNET_COVENANTS_ENABLED, default off; see app.covenants._common). Every endpoint answers
Cache-Control: no-store, and fails closed with
503 "redis_unavailable" when Redis is unavailable. Every Redis key the router writes carries a bounded TTL.

Registration digests (this module; same BIP-340 tagged-hash construction SHA256(TH || TH || network || ...) as the
contracts, network 0x02 on testnet-10 / 0x01 on mainnet, integers u64 little-endian):
- KasGate-Streaming-Vault-Register-v1: cov_id, buyer, seller, capacity_sompi (signed by the buyer)
- KasGate-Node-Stake-Register-v1: cov_id, node, stake_sompi, unbond_age_daa (pinned), len(slug), slug (by the node)
- KasGate-Compute-Voucher-Issue-v1: cov_id, issuer, holder, seller, amount_sompi, expiry_age_daa (pinned) (by issuer)
"""

import asyncio
import contextlib
import json
import logging
import re
import secrets
import struct
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError, WatchError

from app import covenants as cov
from app.bip340 import tagged_hash, verify_schnorr
from app.channels.chain import UtxoIndex, UtxoView, unspent_output
from app.config import get_settings
from app.deps import get_redis
from app.security import RateLimit, RateLimited, enforce_rate_limit, limit_by_ip, rate_limit_subject

logger = logging.getLogger("kasgate.covenants")

COVENANTS_NETWORK: Final = "kaspa:testnet-10"
NETWORK_BYTE: Final = b"\x02"
CovenantsNetworkId = Literal["kaspa:testnet-10", "kaspa:mainnet"]
_NETWORKS_BY_ID: Final = {net.network_id: net for net in cov.NETWORKS}

MIN_STREAMING_CAPACITY_SOMPI: Final = 500_000_000
MIN_VOUCHER_SOMPI: Final = 2 * cov.MIN_OUT
"""Smallest voucher that can ever settle: amount - max(fee, MIN_OUT) >= MIN_OUT (checked by cov.settlement_figures)."""

MAX_BODY_BYTES: Final = 16_384
LOCK_TTL_SECONDS: Final = 30
RECORD_TTL_SECONDS: Final = 30 * 86_400
"""Bounded life of streaming vaults, vouchers and verified stakes (cov.MAX_AGE_DAA is ~30 days on TN10)."""
UNVERIFIED_TTL_SECONDS: Final = 86_400
"""Stakes whose funding output was not verified on-chain expire after a day (and are never listed)."""
LIST_LIMIT_DEFAULT: Final = 50
LIST_LIMIT_MAX: Final = 200
LIST_OFFSET_MAX: Final = 100_000
LIVENESS_CONCURRENCY: Final = 8
NO_STORE: Final = {"Cache-Control": "no-store"}

TAG_REGISTER_STREAMING: Final = "KasGate-Streaming-Vault-Register-v1"
TAG_REGISTER_STAKING: Final = "KasGate-Node-Stake-Register-v1"
TAG_ISSUE_VOUCHER: Final = "KasGate-Compute-Voucher-Issue-v1"

KEY_PREFIX: Final = "kasgate:cov:"
STREAMING_PREFIX: Final = f"{KEY_PREFIX}streaming:"
STAKING_PREFIX: Final = f"{KEY_PREFIX}staking:"
VOUCHER_PREFIX: Final = f"{KEY_PREFIX}voucher:"
CLAIM_PREFIX: Final = f"{KEY_PREFIX}claim:"
LOCK_PREFIX: Final = f"{KEY_PREFIX}lock:"
STAKING_INDEX_ALL: Final = f"{KEY_PREFIX}staking-index:all"
STAKING_INDEX_ACTIVE: Final = f"{KEY_PREFIX}staking-index:active"
STAKING_INDEX_SLASHABLE: Final = f"{KEY_PREFIX}staking-index:slashable"

_STREAMING_ID_RE: Final = re.compile(r"^cvs_[0-9a-f]{32}$")
_STAKING_ID_RE: Final = re.compile(r"^cvk_[0-9a-f]{32}$")
_VOUCHER_ID_RE: Final = re.compile(r"^cvv_[0-9a-f]{32}$")
_SLUG_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_SECP256K1_P: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F

RATE_LIMIT_COVENANTS_WRITE: Final = RateLimit("covenants", "rl_unpaid_proxy_per_minute", 60)
RATE_LIMIT_COVENANTS_READ: Final = RateLimit("covenants_read", "rl_unpaid_proxy_per_minute", 60)

_RELEASE_LUA: Final = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) else return 0 end"
)

# CovenantError codes that are a conflict with already accepted state rather than a bad request.
_CONFLICT_CODES: Final = frozenset({"stale_sequence", "settled_decreased", "amount_decreased"})

# ---------------------------------------------------------------- registration digests


def _u64(value: int) -> bytes:
    return struct.pack("<Q", value)


def _digest(tag: str, *parts: bytes, network: bytes = NETWORK_BYTE) -> bytes:
    return tagged_hash(tag, network + b"".join(parts))


def registration_digest_streaming(
    covenant_id: bytes, buyer_pubkey: bytes, seller_pubkey: bytes, capacity_sompi: int, *, network: bytes = NETWORK_BYTE
) -> bytes:
    return _digest(
        TAG_REGISTER_STREAMING, covenant_id, buyer_pubkey, seller_pubkey, _u64(capacity_sompi), network=network
    )


def registration_digest_staking(
    covenant_id: bytes, node_pubkey: bytes, node_slug: str, stake_sompi: int, *, network: bytes = NETWORK_BYTE
) -> bytes:
    slug = node_slug.encode("utf-8")
    return _digest(
        TAG_REGISTER_STAKING,
        covenant_id,
        node_pubkey,
        _u64(stake_sompi),
        _u64(cov.UNBOND_AGE_DAA),
        _u64(len(slug)),
        slug,
        network=network,
    )


def registration_digest_voucher(
    covenant_id: bytes,
    issuer_pubkey: bytes,
    holder_pubkey: bytes,
    seller_pubkey: bytes,
    amount_sompi: int,
    *,
    network: bytes = NETWORK_BYTE,
) -> bytes:
    return _digest(
        TAG_ISSUE_VOUCHER,
        covenant_id,
        issuer_pubkey,
        holder_pubkey,
        seller_pubkey,
        _u64(amount_sompi),
        _u64(cov.EXPIRY_AGE_DAA),
        network=network,
    )


# ---------------------------------------------------------------- dependencies (overridable in tests)


def get_covenants_network() -> str:
    return get_settings().kaspa_network


def get_covenants_mainnet_enabled() -> bool:
    """Runtime mainnet opt-in (default False until cutover); config.py is untouched, see cov.mainnet_runtime_enabled."""
    return cov.mainnet_runtime_enabled()


def get_covenants_treasury() -> str:
    """The gateway treasury: fee output of every contract and the canonical TN10 slash destination."""
    return get_settings().kasgate_treasury_address


def get_covenants_utxo_index(request: Request) -> UtxoIndex | None:
    """The gateway's own node UTXO index (the payment engine); None when no node is wired (fail closed)."""
    engine = getattr(request.app.state, "engine", None)
    if engine is None or not callable(getattr(engine, "utxos_for_address", None)):
        return None
    return cast("UtxoIndex", engine)


# ---------------------------------------------------------------- errors and the route class


class CovenantApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers

    def response(self) -> JSONResponse:
        return JSONResponse(
            status_code=self.status_code,
            content={"error": self.code, "message": self.message},
            headers={**NO_STORE, **(self.headers or {})},
        )


def covenant_error_response(exc: cov.CovenantError) -> CovenantApiError:
    """Map app.covenants' stable reason codes to HTTP."""
    if exc.code == "bad_signature":
        return CovenantApiError(401, "invalid_signature", exc.message)
    if exc.code == "wrong_network":
        return CovenantApiError(403, "covenants_testnet_only", exc.message)
    if exc.code in _CONFLICT_CODES:
        return CovenantApiError(409, exc.code, exc.message)
    return CovenantApiError(422, exc.code, exc.message)


def _redis_unavailable() -> CovenantApiError:
    return CovenantApiError(
        503, "redis_unavailable", "covenant state is temporarily unavailable", headers={"Retry-After": "5"}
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
            except cov.CovenantError as exc:
                response = covenant_error_response(exc).response()
            except RateLimited as exc:
                response = exc.response()
            except HTTPException as exc:
                if exc.status_code == 503:  # the rate limiter could not reach Redis
                    response = _redis_unavailable().response()
                else:
                    response = JSONResponse(
                        status_code=exc.status_code,
                        content={"error": "http_error", "message": str(exc.detail)},
                        headers=exc.headers,
                    )
            except RedisError:
                logger.warning("covenant state store unavailable", exc_info=True)
                response = _redis_unavailable().response()
            response.headers["Cache-Control"] = "no-store"
            return response

        return handler


async def require_covenants_network(
    network: Annotated[str, Depends(get_covenants_network)],
    mainnet_enabled: Annotated[bool, Depends(get_covenants_mainnet_enabled)],
) -> cov.CovenantNetwork:
    """The network this gateway serves covenants on: testnet-10, or mainnet only behind the explicit runtime opt-in."""
    net = _NETWORKS_BY_ID.get(network)
    if net is None:
        raise CovenantApiError(
            403, "covenants_testnet_only", "KasGate covenants are available on kaspa:testnet-10 only"
        )
    if net.is_mainnet and mainnet_enabled is not True:
        raise CovenantApiError(
            403,
            "covenants_testnet_only",
            "KasGate covenants are available on kaspa:testnet-10 only (mainnet is disabled until cutover)",
        )
    return net


require_testnet = require_covenants_network
"""Backwards-compatible name of the router-wide network gate."""
CovenantNet = Annotated[cov.CovenantNetwork, Depends(require_covenants_network)]


def _gate(net: cov.CovenantNetwork) -> dict[str, Any]:
    """Network kwargs for every app.covenants call (the router gate above already enforced the mainnet opt-in)."""
    return {"network": net.network_id, "mainnet_enabled": net.is_mainnet}


def _require_record_network(record_network: str, net: cov.CovenantNetwork) -> None:
    if record_network != net.network_id:
        raise CovenantApiError(409, "network_mismatch", "this record was registered on another network")


router = APIRouter(
    prefix="/v1/covenants",
    tags=["covenants"],
    route_class=CovenantRoute,
    dependencies=[Depends(require_covenants_network)],
)
write_limit = Depends(limit_by_ip(RATE_LIMIT_COVENANTS_WRITE))
read_limit = Depends(limit_by_ip(RATE_LIMIT_COVENANTS_READ))


async def params_read_limit(request: Request, redis: Annotated[Redis, Depends(get_redis)]) -> None:
    """Per-IP read limit for the static params document; fail-open (served anyway) when Redis is unreachable."""
    try:
        await enforce_rate_limit(redis, RATE_LIMIT_COVENANTS_READ, rate_limit_subject(request))
    except (RedisError, HTTPException) as exc:
        if isinstance(exc, HTTPException) and exc.status_code != 503:
            raise
        logger.warning("rate limiter unavailable for /v1/covenants/params; serving the static document")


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
ScriptInt = Annotated[int, Field(strict=True, ge=1, le=cov.MAX_SCRIPT_INT)]
"""Script integers are signed 8-byte numbers: 1..2**63-1."""
FeeBaseSompi = Annotated[int, Field(strict=True, ge=1, le=cov.MAX_FEE_BASE_SOMPI)]
"""Fee-bearing amounts must keep the script's amount * 15 + 999 below 2**63."""
OutputIndex = Annotated[int, Field(strict=True, ge=0, le=2**32 - 1)]
Slug = Annotated[str, Field(min_length=1, max_length=64, pattern=_SLUG_RE.pattern)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class StreamingRegisterRequest(_Request):
    buyer_pubkey: PubkeyHex
    seller_pubkey: PubkeyHex
    covenant_id: Hash32Hex
    capacity_sompi: FeeBaseSompi
    buyer_sig: SigHex


class StreamingBatchRequest(_Request):
    sequence: ScriptInt
    batch_calls: ScriptInt
    settled_sompi: FeeBaseSompi
    voucher_sig: SigHex


class StakingRegisterRequest(_Request):
    node_pubkey: PubkeyHex
    node_slug: Slug
    covenant_id: Hash32Hex
    stake_sompi: Annotated[int, Field(strict=True, ge=1, le=cov.MAX_SCRIPT_INT)]
    node_sig: SigHex
    funding_txid: Hash32Hex | None = None
    funding_index: OutputIndex | None = None


class SlashProofRequest(_Request):
    epoch_hash: Hash32Hex
    payload_a: Hash32Hex
    payload_b: Hash32Hex
    sig_a: SigHex
    sig_b: SigHex


class VoucherIssueRequest(_Request):
    issuer_pubkey: PubkeyHex
    holder_pubkey: PubkeyHex
    seller_pubkey: PubkeyHex
    covenant_id: Hash32Hex
    amount_sompi: FeeBaseSompi
    issuer_sig: SigHex
    expiry_age_daa: Annotated[int, Field(strict=True, ge=0, le=cov.MAX_SCRIPT_INT)] | None = None
    """Optional; pinned to cov.EXPIRY_AGE_DAA (any other value is rejected)."""


class VoucherTransferRequest(_Request):
    sub_agent_pubkey: PubkeyHex
    cap_sompi: FeeBaseSompi
    holder_sig: SigHex


class VoucherRedeemRequest(_Request):
    redeemer_pubkey: PubkeyHex
    sequence: ScriptInt
    amount_sompi: FeeBaseSompi
    redeemer_sig: SigHex


# ---------------------------------------------------------------- stored state


class _State(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CloseFigures(_State):
    amount_sompi: int
    fee_sompi: int
    seller_out_sompi: int
    treasury_out_sompi: int
    change_min_sompi: int | None

    @classmethod
    def of(cls, figures: cov.SettlementFigures) -> "CloseFigures":
        return cls(
            amount_sompi=figures.amount_sompi,
            fee_sompi=figures.fee_sompi,
            seller_out_sompi=figures.seller_out_sompi,
            treasury_out_sompi=figures.treasury_out_sompi,
            change_min_sompi=figures.change_min_sompi,
        )


class StreamingVault(_State):
    vault_id: str
    network: CovenantsNetworkId = COVENANTS_NETWORK
    asset: Literal["KAS"] = "KAS"
    kind: Literal["streaming"] = "streaming"
    status: Literal["active"] = "active"
    covenant_id: str
    buyer_pubkey: str
    seller_pubkey: str
    capacity_sompi: int
    buyer_sig: str
    vault_address: str
    script_public_key: str
    timeout_age_daa: int
    last_sequence: int = 0
    last_batch_calls: int = 0
    last_settled_sompi: int = 0
    latest_voucher_sig: str | None = None
    close_figures: CloseFigures | None = None
    created_at: str
    updated_at: str
    expires_at: str


class FraudProof(_State):
    verified: Literal[True] = True
    epoch_hash: str
    payload_a: str
    payload_b: str
    sig_a: str
    sig_b: str
    digest_a: str
    digest_b: str
    min_slash_output_sompi: int | None
    submitted_at: str


class StakingVault(_State):
    vault_id: str
    network: CovenantsNetworkId = COVENANTS_NETWORK
    asset: Literal["KAS"] = "KAS"
    kind: Literal["staking"] = "staking"
    # "spent": the funding outpoint left the node's UTXO index (unbonded, slashed or otherwise spent); never listed.
    status: Literal["active", "slashable", "spent"] = "active"
    covenant_id: str
    node_pubkey: str
    node_slug: str
    stake_sompi: int
    min_stake_sompi: int
    unbond_age_daa: int
    node_sig: str
    slash_address: str
    slash_spk: str
    vault_address: str
    script_public_key: str
    funding_verified: bool
    funding_txid: str | None = None
    funding_index: int | None = None
    fraud_proof: FraudProof | None = None
    spent_at: str | None = None
    created_at: str
    updated_at: str
    expires_at: str


class Delegation(_State):
    sub_agent_pubkey: str
    cap_sompi: int
    holder_sig: str
    digest: str
    delegated_at: str


class Redemption(_State):
    redeemer_pubkey: str
    delegated: bool
    sequence: int
    amount_sompi: int
    redeemer_sig: str
    digest: str
    figures: CloseFigures
    redeemed_at: str


class Voucher(_State):
    voucher_id: str
    network: CovenantsNetworkId = COVENANTS_NETWORK
    asset: Literal["KAS"] = "KAS"
    kind: Literal["voucher"] = "voucher"
    voucher_model: Literal["covenant-bound-kas"] = "covenant-bound-kas"
    status: Literal["active", "redeemed"] = "active"
    covenant_id: str
    issuer_pubkey: str
    holder_pubkey: str
    seller_pubkey: str
    amount_sompi: int
    expiry_age_daa: int
    issuer_sig: str
    voucher_address: str
    script_public_key: str
    active_redeemer_pubkey: str
    delegation: Delegation | None = None
    redemption: Redemption | None = None
    created_at: str
    updated_at: str
    expires_at: str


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


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _expiry(ttl_seconds: int) -> tuple[str, float]:
    """(ISO expiry, epoch-ms score) for a record written now with ttl_seconds."""
    at = _now().timestamp() + ttl_seconds
    return _iso(datetime.fromtimestamp(at, UTC)), at * 1000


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
        raise CovenantApiError(
            409, "busy", "another update to this record is in progress; retry", headers={"Retry-After": "1"}
        )
    try:
        yield
    finally:
        try:
            await release_if_equal(redis, key, token)
        except RedisError:
            logger.warning("could not release covenant lock %s", name)


class Claims:
    """SET NX EX claims (covenant id, node slug, funding outpoint) released again unless the registration commits."""

    def __init__(self, redis: Redis, owner: str, ttl_seconds: int) -> None:
        self._redis = redis
        self._owner = owner
        self._ttl = ttl_seconds
        self._held: list[str] = []

    async def claim(self, name: str, code: str, message: str) -> None:
        key = f"{CLAIM_PREFIX}{name}"
        if not await self._redis.set(key, self._owner, nx=True, ex=self._ttl):
            raise CovenantApiError(409, code, message)
        self._held.append(key)

    async def release(self) -> None:
        for key in self._held:
            try:
                await release_if_equal(self._redis, key, self._owner)
            except RedisError:
                logger.warning("could not release covenant claim %s", key)
        self._held.clear()


@contextlib.asynccontextmanager
async def claims(redis: Redis, owner: str, ttl_seconds: int) -> AsyncIterator[Claims]:
    held = Claims(redis, owner, ttl_seconds)
    try:
        yield held
    except BaseException:
        await held.release()
        raise


async def _crypto[T](function: Callable[..., T], **kwargs: Any) -> T:
    """Run a CPU-bound app.covenants call (pure-Python Schnorr, SilverScript compile) off the event loop."""
    return await asyncio.to_thread(function, **kwargs)


def _b(value: str) -> bytes:
    return bytes.fromhex(value)


def _covenant_id(value: str) -> bytes:
    """Refuse an all-zero covenant id (a UTXO with no covenant binding): CovenantError zero_covenant_id -> 422."""
    return cov.require_covenant_id(_b(value))


def _require_signature(digest: bytes, pubkey: str, signature: str, what: str) -> None:
    if not verify_schnorr(digest, _b(pubkey), _b(signature)):
        raise CovenantApiError(401, "invalid_signature", f"{what} signature does not verify")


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


def _ttl_left(expires_at: str) -> int:
    """Seconds until an existing record's fixed expiry (updates never extend a record's life)."""
    left = int(datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp() - _now().timestamp())
    return max(left, 1)


# ---------------------------------------------------------------- params


def _pin(pin: cov.ContractPin) -> dict[str, Any]:
    return pin.model_dump(mode="json")


def _entrypoints(pin: cov.ContractPin) -> set[str]:
    return {entry.name for entry in pin.entrypoints}


def _ordered(pin: cov.ContractPin, wanted: tuple[str, ...]) -> list[str]:
    names = _entrypoints(pin)
    return [name for name in wanted if name in names]


@router.get("/params", dependencies=[Depends(params_read_limit)])
async def covenant_params(treasury: Annotated[str, Depends(get_covenants_treasury)], net: CovenantNet) -> JSONResponse:
    params = cov.get_covenant_params(**_gate(net))
    stream_pin, stake_pin, voucher_pin = params.streaming_vault, params.node_staking_vault, params.compute_voucher
    slash_spk = await _crypto(cov.slash_script_public_key, address=treasury, **_gate(net))
    return JSONResponse(
        content={
            "network": net.network_id,
            "mainnet_enabled": net.is_mainnet,
            "asset": "KAS",
            "network_byte": params.network_byte,
            "address_prefix": params.address_prefix,
            "compiler_version": params.compiler_version,
            "min_out_sompi": params.min_out_sompi,
            "fee_per_mille": params.fee_per_mille,
            "fee_bps": params.fee_bps,
            "fee_rule": params.fee_rule,
            "max_miner_fee_sompi": params.max_miner_fee_sompi,
            "max_script_int": params.max_script_int,
            "max_fee_base_sompi": params.max_fee_base_sompi,
            "close_cutoff_buffer_daa": params.close_cutoff_buffer_daa,
            "max_age_daa": params.max_age_daa,
            "streaming": {
                "domain_separator": cov.STREAMING_TAG,
                "registration_domain_separator": TAG_REGISTER_STREAMING,
                "timeout_age_daa": params.streaming_timeout_age_daa,
                "min_timeout_age_daa": params.min_streaming_timeout_age_daa,
                "min_capacity_sompi": MIN_STREAMING_CAPACITY_SOMPI,
                "close_paths": _ordered(stream_pin, ("coop_close", "batch_close", "refund")),
            },
            "staking": {
                "domain_separator": cov.EQUIVOCATION_TAG,
                "registration_domain_separator": TAG_REGISTER_STAKING,
                "min_stake_sompi": params.min_stake_sompi,
                "min_stake_funding_sompi": params.min_stake_funding_sompi,
                "unbond_age_daa": params.unbond_age_daa,
                "min_unbond_age_daa": params.min_unbond_age_daa,
                "state_active": params.staking_state_active,
                "state_unbonding": params.staking_state_unbonding,
                "unbond_paths": _ordered(stake_pin, ("initiate_unbond", "complete_unbond")),
                "slash_paths": _ordered(stake_pin, ("slash",)),
                "slash_address": treasury,
                "slash_spk": slash_spk.hex(),
                "listing": "funding_verified_only",
            },
            "vouchers": {
                "asset": "KAS",
                "voucher_model": "covenant-bound-kas",
                "transfer_domain_separator": cov.TRANSFER_TAG,
                "redemption_domain_separator": cov.REDEMPTION_TAG,
                "issue_domain_separator": TAG_ISSUE_VOUCHER,
                "expiry_age_daa": params.voucher_expiry_age_daa,
                "min_expiry_age_daa": params.min_voucher_expiry_age_daa,
                "min_amount_sompi": MIN_VOUCHER_SOMPI,
                "delegation": "single",
                "redemption": "single_spend",
                "redeem_paths": _ordered(voucher_pin, ("redeem", "redeem_delegated")),
                "refund_paths": _ordered(voucher_pin, ("refund",)),
            },
            "contracts": {
                "streaming_vault": _pin(stream_pin),
                "node_staking_vault": _pin(stake_pin),
                "compute_voucher": _pin(voucher_pin),
            },
        },
        headers=NO_STORE,
    )


# ---------------------------------------------------------------- streaming vaults


@router.post("/streaming/register", status_code=201, dependencies=[write_limit])
async def streaming_register(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    treasury: Annotated[str, Depends(get_covenants_treasury)],
    net: CovenantNet,
) -> JSONResponse:
    body = await parse_body(request, StreamingRegisterRequest)
    covenant_id = _covenant_id(body.covenant_id)
    if body.capacity_sompi < MIN_STREAMING_CAPACITY_SOMPI:
        raise CovenantApiError(
            422, "capacity_too_low", f"capacity_sompi must be at least {MIN_STREAMING_CAPACITY_SOMPI}"
        )
    buyer, seller = _b(body.buyer_pubkey), _b(body.seller_pubkey)
    # Raises same_party for buyer == seller; the SPK is what the funding output must carry.
    spk = await _crypto(
        cov.streaming_vault_script_public_key,
        buyer_pubkey=buyer,
        seller_pubkey=seller,
        treasury_address=treasury,
        **_gate(net),
    )
    address = await _crypto(
        cov.streaming_vault_address, buyer_pubkey=buyer, seller_pubkey=seller, treasury_address=treasury, **_gate(net)
    )
    digest = registration_digest_streaming(covenant_id, buyer, seller, body.capacity_sompi, network=net.network_byte)
    await asyncio.to_thread(_require_signature, digest, body.buyer_pubkey, body.buyer_sig, "buyer_sig registration")
    vault_id = f"cvs_{secrets.token_hex(16)}"
    expires_at, _ = _expiry(RECORD_TTL_SECONDS)
    now = _iso(_now())
    vault = StreamingVault(
        vault_id=vault_id,
        covenant_id=body.covenant_id,
        buyer_pubkey=body.buyer_pubkey,
        seller_pubkey=body.seller_pubkey,
        capacity_sompi=body.capacity_sompi,
        buyer_sig=body.buyer_sig,
        network=net.network_id,
        vault_address=address,
        script_public_key=spk.hex(),
        timeout_age_daa=cov.STREAMING_TIMEOUT_AGE_DAA,
        created_at=now,
        updated_at=now,
        expires_at=expires_at,
    )
    async with claims(redis, vault_id, RECORD_TTL_SECONDS) as held:
        await held.claim(
            f"streaming:covenant:{body.covenant_id}:{body.buyer_pubkey}",
            "covenant_id_registered",
            "this covenant_id is already registered",
        )
        await redis.set(f"{STREAMING_PREFIX}{vault_id}", vault.model_dump_json(), ex=RECORD_TTL_SECONDS)
    return _json(vault, 201)


@router.post("/streaming/{vault_id}/batch", dependencies=[write_limit])
async def streaming_batch(
    vault_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    net: CovenantNet,
) -> JSONResponse:
    _valid_id(_STREAMING_ID_RE, vault_id, "vault")
    body = await parse_body(request, StreamingBatchRequest)
    key = f"{STREAMING_PREFIX}{vault_id}"
    async with exclusive(redis, f"streaming:{vault_id}"):
        vault = await _load(redis, key, StreamingVault)
        if vault is None:
            raise _not_found("vault")
        _require_record_network(vault.network, net)
        if body.batch_calls < vault.last_batch_calls:
            raise CovenantApiError(409, "batch_calls_decreased", "batch_calls must not decrease")
        verified = await _crypto(
            cov.verify_streaming_batch_voucher,
            **_gate(net),
            covenant_id=_b(vault.covenant_id),
            buyer_pubkey=_b(vault.buyer_pubkey),
            sequence=body.sequence,
            batch_calls=body.batch_calls,
            settled_sompi=body.settled_sompi,
            signature=_b(body.voucher_sig),
            capacity_sompi=vault.capacity_sompi,
            previous_sequence=vault.last_sequence,
            previous_settled_sompi=vault.last_settled_sompi,
        )
        vault.last_sequence = verified.sequence
        vault.last_batch_calls = verified.batch_calls
        vault.last_settled_sompi = verified.settled_sompi
        vault.latest_voucher_sig = body.voucher_sig
        vault.close_figures = CloseFigures.of(verified.figures)
        vault.updated_at = _iso(_now())
        await redis.set(key, vault.model_dump_json(), ex=_ttl_left(vault.expires_at))
    return _json(vault)


@router.get("/streaming/{vault_id}", dependencies=[read_limit])
async def streaming_get(vault_id: str, redis: Annotated[Redis, Depends(get_redis)]) -> JSONResponse:
    _valid_id(_STREAMING_ID_RE, vault_id, "vault")
    vault = await _load(redis, f"{STREAMING_PREFIX}{vault_id}", StreamingVault)
    if vault is None:
        raise _not_found("vault")
    return _json(vault)


# ---------------------------------------------------------------- KasRelay node staking vaults


def _funding_unavailable() -> CovenantApiError:
    return CovenantApiError(503, "funding_lookup_unavailable", "funding verification is unavailable")


async def _live_output(node: UtxoIndex | None, address: str, txid: str, index: int) -> UtxoView | None:
    """The outpoint from the gateway's own node UTXO index (None once spent); any node failure fails closed (503)."""
    if node is None:
        raise _funding_unavailable()
    try:
        return await unspent_output(node, address, txid, index)
    except Exception:
        logger.warning("covenant funding UTXO lookup failed", exc_info=True)
        raise _funding_unavailable() from None


async def _verify_funding(
    node: UtxoIndex | None,
    *,
    address: str,
    txid: str,
    index: int,
    spk_hex: str,
    stake_sompi: int,
    covenant_id: str,
) -> None:
    """The funding output is still UNSPENT in the node's UTXO index, pays the vault's P2SH SPK, carries exactly the
    registered stake (>= MIN_STAKE_FUNDING_SOMPI, checked by the caller) and is bound to this covenant id on chain."""
    output = await _live_output(node, address, txid, index)
    if output is None:
        raise CovenantApiError(
            422, "funding_not_found", "funding_txid:funding_index is not an unspent output in the node's UTXO index"
        )
    if output.script_public_key.lower() != spk_hex:
        raise CovenantApiError(422, "funding_spk_mismatch", "funding output does not pay the staking vault script")
    if output.amount_sompi != stake_sompi:
        raise CovenantApiError(422, "funding_amount_mismatch", "funding output amount differs from stake_sompi")
    if output.covenant_id is None or output.covenant_id != covenant_id.lower():
        raise CovenantApiError(
            422, "funding_covenant_mismatch", "funding output's on-chain covenant_id differs from covenant_id"
        )


async def _funding_live(node: UtxoIndex | None, vault: StakingVault) -> bool:
    if vault.funding_txid is None or vault.funding_index is None:
        return False
    output = await _live_output(node, vault.vault_address, vault.funding_txid, vault.funding_index)
    return (
        output is not None
        and output.script_public_key.lower() == vault.script_public_key
        and output.amount_sompi == vault.stake_sompi
        and output.covenant_id == vault.covenant_id.lower()
    )


def _as_spent(vault: StakingVault) -> StakingVault:
    now = _iso(_now())
    return vault.model_copy(update={"status": "spent", "funding_verified": False, "spent_at": now, "updated_at": now})


async def _demote_spent(redis: Redis, vault: StakingVault) -> StakingVault:
    """Persist status "spent" / funding_verified false and drop the vault from every listing index."""
    key = f"{STAKING_PREFIX}{vault.vault_id}"
    try:
        async with exclusive(redis, f"staking:{vault.vault_id}"):
            current = await _load(redis, key, StakingVault)
            if current is None:
                return _as_spent(vault)
            if current.status == "spent":
                return current
            demoted = _as_spent(current)
            async with redis.pipeline(transaction=True) as pipe:
                pipe.set(key, demoted.model_dump_json(), ex=_ttl_left(current.expires_at))
                for index in (STAKING_INDEX_ALL, STAKING_INDEX_ACTIVE, STAKING_INDEX_SLASHABLE):
                    pipe.zrem(index, vault.vault_id)
                await pipe.execute()
            logger.info("staking vault %s demoted: funding output no longer unspent", vault.vault_id)
            return demoted
    except CovenantApiError as exc:
        if exc.status_code != 409:
            raise
        # Another writer holds the vault: still never report it as live; the next read persists the demotion.
        return _as_spent(vault)


async def _refresh_liveness(redis: Redis, node: UtxoIndex | None, vault: StakingVault) -> StakingVault:
    """Verified vaults are re-checked against the node's UTXO index on every read (fail closed if unavailable)."""
    if not vault.funding_verified or vault.status == "spent":
        return vault
    if await _funding_live(node, vault):
        return vault
    return await _demote_spent(redis, vault)


@router.post("/staking/register", status_code=201, dependencies=[write_limit])
async def staking_register(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    treasury: Annotated[str, Depends(get_covenants_treasury)],
    utxo_index: Annotated[UtxoIndex | None, Depends(get_covenants_utxo_index)],
    net: CovenantNet,
) -> JSONResponse:
    body = await parse_body(request, StakingRegisterRequest)
    covenant_id = _covenant_id(body.covenant_id)
    if body.stake_sompi < cov.MIN_STAKE_FUNDING_SOMPI:
        raise CovenantApiError(
            422,
            "stake_too_low",
            f"stake_sompi must be at least {cov.MIN_STAKE_FUNDING_SOMPI} (min stake + max miner fee)",
        )
    if (body.funding_txid is None) != (body.funding_index is None):
        raise CovenantApiError(422, "invalid_request", "funding_txid and funding_index go together")
    node = _b(body.node_pubkey)
    # The canonical TN10 slash destination is the gateway treasury; the node may never pay itself (self_slash_spk).
    slash_spk = await _crypto(cov.slash_script_public_key, address=treasury, **_gate(net))
    cov.validate_slash_spk(slash_spk, node_pubkey=node, canonical_treasury_spk=slash_spk)
    # Funding always uses state ACTIVE (init_state 0) and the pinned UNBOND_AGE_DAA / MIN_STAKE_SOMPI.
    spk = await _crypto(cov.staking_vault_script_public_key, node_pubkey=node, slash_address=treasury, **_gate(net))
    address = await _crypto(cov.staking_vault_address, node_pubkey=node, slash_address=treasury, **_gate(net))
    digest = registration_digest_staking(covenant_id, node, body.node_slug, body.stake_sompi, network=net.network_byte)
    await asyncio.to_thread(_require_signature, digest, body.node_pubkey, body.node_sig, "node_sig registration")
    verified = body.funding_txid is not None and body.funding_index is not None
    if body.funding_txid is not None and body.funding_index is not None:
        await _verify_funding(
            utxo_index,
            address=address,
            txid=body.funding_txid,
            index=body.funding_index,
            spk_hex=spk.hex(),
            stake_sompi=body.stake_sompi,
            covenant_id=body.covenant_id,
        )
    ttl = RECORD_TTL_SECONDS if verified else UNVERIFIED_TTL_SECONDS
    vault_id = f"cvk_{secrets.token_hex(16)}"
    expires_at, score = _expiry(ttl)
    now = _iso(_now())
    vault = StakingVault(
        network=net.network_id,
        vault_id=vault_id,
        covenant_id=body.covenant_id,
        node_pubkey=body.node_pubkey,
        node_slug=body.node_slug,
        stake_sompi=body.stake_sompi,
        min_stake_sompi=cov.MIN_STAKE_SOMPI,
        unbond_age_daa=cov.UNBOND_AGE_DAA,
        node_sig=body.node_sig,
        slash_address=treasury,
        slash_spk=slash_spk.hex(),
        vault_address=address,
        script_public_key=spk.hex(),
        funding_verified=verified,
        funding_txid=body.funding_txid,
        funding_index=body.funding_index,
        created_at=now,
        updated_at=now,
        expires_at=expires_at,
    )
    async with claims(redis, vault_id, ttl) as held:
        # Unverified registrations never take global names, so they cannot squat a funded node's covenant id or slug.
        scope = "" if verified else f":unverified:{body.node_pubkey}"
        await held.claim(
            f"staking:covenant:{body.covenant_id}{scope}",
            "covenant_id_registered",
            "this covenant_id is already registered",
        )
        await held.claim(
            f"staking:slug:{body.node_slug}{scope}", "node_slug_taken", "this node_slug is already registered"
        )
        if verified:
            await held.claim(
                f"staking:funding:{body.funding_txid}:{body.funding_index}",
                "funding_already_registered",
                "this funding output already backs another staking vault",
            )
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(f"{STAKING_PREFIX}{vault_id}", vault.model_dump_json(), ex=ttl)
            if verified:
                # Only on-chain verified stakes (>= MIN_STAKE_FUNDING_SOMPI, canonical slash SPK) are ever listed.
                for index in (STAKING_INDEX_ALL, STAKING_INDEX_ACTIVE):
                    pipe.zadd(index, {vault_id: score})
                    pipe.expire(index, RECORD_TTL_SECONDS)
            await pipe.execute()
    return _json(vault, 201)


@router.post("/staking/{vault_id}/slash-proof", dependencies=[write_limit])
async def staking_slash_proof(
    vault_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    treasury: Annotated[str, Depends(get_covenants_treasury)],
    node: Annotated[UtxoIndex | None, Depends(get_covenants_utxo_index)],
    net: CovenantNet,
) -> JSONResponse:
    """Permissionless: anyone may submit two different payloads for one epoch that the node signed."""
    _valid_id(_STAKING_ID_RE, vault_id, "vault")
    body = await parse_body(request, SlashProofRequest)
    key = f"{STAKING_PREFIX}{vault_id}"
    # A verified vault flips to slashable only while its funding output is STILL unspent in the node's UTXO index,
    # re-checked here (not just on reads): a spent one is demoted to "spent" and the proof is rejected; an unavailable
    # node fails closed (503) and the vault stays untouched.
    existing = await _load(redis, key, StakingVault)
    if existing is None:
        raise _not_found("vault")
    if existing.funding_verified and existing.status == "active":
        existing = await _refresh_liveness(redis, node, existing)
        if existing.status == "spent":
            raise CovenantApiError(409, "vault_spent", "this staking vault's funding output is already spent")
    _require_record_network(existing.network, net)
    expected_slash_spk = await _crypto(cov.slash_script_public_key, address=treasury, **_gate(net))
    async with exclusive(redis, f"staking:{vault_id}"):
        vault = await _load(redis, key, StakingVault)
        if vault is None:
            raise _not_found("vault")
        if vault.status == "spent":
            raise CovenantApiError(409, "vault_spent", "this staking vault's funding output is already spent")
        if vault.status != "active":
            raise CovenantApiError(409, "already_slashable", "this vault is already slashable")
        if not vault.funding_verified:
            raise CovenantApiError(409, "funding_unverified", "this staking vault's funding was never verified")
        proof = await _crypto(
            cov.verify_equivocation_proof,
            **_gate(net),
            covenant_id=_b(vault.covenant_id),
            node_pubkey=_b(vault.node_pubkey),
            epoch_hash=_b(body.epoch_hash),
            payload_a=_b(body.payload_a),
            sig_a=_b(body.sig_a),
            payload_b=_b(body.payload_b),
            sig_b=_b(body.sig_b),
            stake_sompi=vault.stake_sompi,
            min_stake_sompi=cov.MIN_STAKE_SOMPI,
            slash_spk=_b(vault.slash_spk),
            expected_slash_spk=expected_slash_spk,
        )
        now = _iso(_now())
        vault.status = "slashable"
        vault.updated_at = now
        vault.fraud_proof = FraudProof(
            epoch_hash=body.epoch_hash,
            payload_a=body.payload_a,
            payload_b=body.payload_b,
            sig_a=body.sig_a,
            sig_b=body.sig_b,
            digest_a=proof.digest_a.hex(),
            digest_b=proof.digest_b.hex(),
            min_slash_output_sompi=proof.min_slash_output_sompi,
            submitted_at=now,
        )
        ttl = _ttl_left(vault.expires_at)
        async with redis.pipeline(transaction=True) as pipe:
            pipe.set(key, vault.model_dump_json(), ex=ttl)
            if vault.funding_verified:
                pipe.zrem(STAKING_INDEX_ACTIVE, vault_id)
                pipe.zadd(STAKING_INDEX_SLASHABLE, {vault_id: _now().timestamp() * 1000 + ttl * 1000})
                pipe.expire(STAKING_INDEX_SLASHABLE, RECORD_TTL_SECONDS)
            await pipe.execute()
    return _json(vault)


def _query_int(request: Request, name: str, default: int, low: int, high: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    if not raw.isascii() or not raw.isdigit() or len(raw) > 9 or not low <= int(raw) <= high:
        raise CovenantApiError(422, "invalid_request", f"{name} must be an integer from {low} to {high}")
    return int(raw)


@router.get("/staking", dependencies=[read_limit])
async def staking_list(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    node: Annotated[UtxoIndex | None, Depends(get_covenants_utxo_index)],
) -> JSONResponse:
    """Funding-verified TN10 staking vaults whose funding output is still unspent (re-checked against the node's UTXO
    index on every read; spent vaults are demoted to status "spent" and dropped from every listing)."""
    status = request.query_params.get("status")
    if status not in (None, "active", "slashable"):
        raise CovenantApiError(422, "invalid_request", "status must be active or slashable")
    limit = _query_int(request, "limit", LIST_LIMIT_DEFAULT, 1, LIST_LIMIT_MAX)
    offset = _query_int(request, "offset", 0, 0, LIST_OFFSET_MAX)
    index = {None: STAKING_INDEX_ALL, "active": STAKING_INDEX_ACTIVE, "slashable": STAKING_INDEX_SLASHABLE}[status]
    # Index scores are the records' expiry times: drop members whose record has expired.
    await redis.zremrangebyscore(index, "-inf", _now().timestamp() * 1000)
    members = await redis.zrevrange(index, offset, offset + limit - 1)
    ids = [text for member in members if (text := _text(member)) is not None]
    candidates: list[StakingVault] = []
    if ids:
        for raw in await redis.mget([f"{STAKING_PREFIX}{i}" for i in ids]):
            text = _text(raw)
            if text is None:
                continue
            try:
                vault = StakingVault.model_validate_json(text)
            except ValidationError:
                logger.error("corrupt staking record skipped in listing")
                continue
            if vault.funding_verified and vault.stake_sompi >= cov.MIN_STAKE_FUNDING_SOMPI:
                candidates.append(vault)
    gate = asyncio.Semaphore(LIVENESS_CONCURRENCY)

    async def refreshed(vault: StakingVault) -> StakingVault:
        async with gate:
            return await _refresh_liveness(redis, node, vault)

    checked = await asyncio.gather(*(refreshed(vault) for vault in candidates))
    vaults = [vault.model_dump(mode="json") for vault in checked if vault.status != "spent" and vault.funding_verified]
    total = int(await redis.zcard(index))
    return JSONResponse(
        content={"vaults": vaults, "total": total, "limit": limit, "offset": offset, "status": status},
        headers=NO_STORE,
    )


@router.get("/staking/{vault_id}", dependencies=[read_limit])
async def staking_get(
    vault_id: str,
    redis: Annotated[Redis, Depends(get_redis)],
    node: Annotated[UtxoIndex | None, Depends(get_covenants_utxo_index)],
) -> JSONResponse:
    _valid_id(_STAKING_ID_RE, vault_id, "vault")
    vault = await _load(redis, f"{STAKING_PREFIX}{vault_id}", StakingVault)
    if vault is None:
        raise _not_found("vault")
    return _json(await _refresh_liveness(redis, node, vault))


# ---------------------------------------------------------------- compute credit vouchers


@router.post("/vouchers/issue", status_code=201, dependencies=[write_limit])
async def voucher_issue(
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    treasury: Annotated[str, Depends(get_covenants_treasury)],
    net: CovenantNet,
) -> JSONResponse:
    body = await parse_body(request, VoucherIssueRequest)
    covenant_id = _covenant_id(body.covenant_id)
    if body.expiry_age_daa is not None and body.expiry_age_daa != cov.EXPIRY_AGE_DAA:
        raise CovenantApiError(422, "expiry_age_mismatch", f"expiry_age_daa is pinned to {cov.EXPIRY_AGE_DAA}")
    # The voucher must be able to settle at least once: amount - fee >= MIN_OUT (raises below_min_out).
    cov.settlement_figures(body.amount_sompi, body.amount_sompi)
    holder, seller = _b(body.holder_pubkey), _b(body.seller_pubkey)
    spk = await _crypto(
        cov.voucher_script_public_key,
        holder_pubkey=holder,
        seller_pubkey=seller,
        treasury_address=treasury,
        **_gate(net),
    )
    address = await _crypto(
        cov.voucher_address, holder_pubkey=holder, seller_pubkey=seller, treasury_address=treasury, **_gate(net)
    )
    digest = registration_digest_voucher(
        covenant_id, _b(body.issuer_pubkey), holder, seller, body.amount_sompi, network=net.network_byte
    )
    await asyncio.to_thread(_require_signature, digest, body.issuer_pubkey, body.issuer_sig, "issuer_sig")
    voucher_id = f"cvv_{secrets.token_hex(16)}"
    expires_at, _ = _expiry(RECORD_TTL_SECONDS)
    now = _iso(_now())
    voucher = Voucher(
        network=net.network_id,
        voucher_id=voucher_id,
        covenant_id=body.covenant_id,
        issuer_pubkey=body.issuer_pubkey,
        holder_pubkey=body.holder_pubkey,
        seller_pubkey=body.seller_pubkey,
        amount_sompi=body.amount_sompi,
        expiry_age_daa=cov.EXPIRY_AGE_DAA,
        issuer_sig=body.issuer_sig,
        voucher_address=address,
        script_public_key=spk.hex(),
        active_redeemer_pubkey=body.holder_pubkey,
        created_at=now,
        updated_at=now,
        expires_at=expires_at,
    )
    async with claims(redis, voucher_id, RECORD_TTL_SECONDS) as held:
        await held.claim(
            f"voucher:covenant:{body.covenant_id}:{body.issuer_pubkey}",
            "covenant_id_registered",
            "this covenant_id is already registered",
        )
        await redis.set(f"{VOUCHER_PREFIX}{voucher_id}", voucher.model_dump_json(), ex=RECORD_TTL_SECONDS)
    return _json(voucher, 201)


def _not_active() -> CovenantApiError:
    return CovenantApiError(409, "already_redeemed", "this voucher was already redeemed")


@router.post("/vouchers/{voucher_id}/transfer", dependencies=[write_limit])
async def voucher_transfer(
    voucher_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    net: CovenantNet,
) -> JSONResponse:
    """Single delegation: the holder delegates up to cap_sompi to exactly one sub-agent, once."""
    _valid_id(_VOUCHER_ID_RE, voucher_id, "voucher")
    body = await parse_body(request, VoucherTransferRequest)
    key = f"{VOUCHER_PREFIX}{voucher_id}"
    async with exclusive(redis, f"voucher:{voucher_id}"):
        voucher = await _load(redis, key, Voucher)
        if voucher is None:
            raise _not_found("voucher")
        _require_record_network(voucher.network, net)
        if voucher.status != "active":
            raise _not_active()
        if voucher.delegation is not None:
            raise CovenantApiError(409, "already_delegated", "this voucher is already delegated to a sub-agent")
        transfer = await _crypto(
            cov.verify_voucher_transfer,
            **_gate(net),
            covenant_id=_b(voucher.covenant_id),
            holder_pubkey=_b(voucher.holder_pubkey),
            sub_agent_pubkey=_b(body.sub_agent_pubkey),
            cap_sompi=body.cap_sompi,
            signature=_b(body.holder_sig),
            voucher_value_sompi=voucher.amount_sompi,
        )
        now = _iso(_now())
        voucher.delegation = Delegation(
            sub_agent_pubkey=body.sub_agent_pubkey,
            cap_sompi=transfer.cap_sompi,
            holder_sig=body.holder_sig,
            digest=transfer.digest.hex(),
            delegated_at=now,
        )
        voucher.active_redeemer_pubkey = body.sub_agent_pubkey
        voucher.updated_at = now
        await redis.set(key, voucher.model_dump_json(), ex=_ttl_left(voucher.expires_at))
    return _json(voucher)


@router.post("/vouchers/{voucher_id}/redeem", dependencies=[write_limit])
async def voucher_redeem(
    voucher_id: str,
    request: Request,
    redis: Annotated[Redis, Depends(get_redis)],
    net: CovenantNet,
) -> JSONResponse:
    """Single spend by the one active redeemer (the sub-agent when delegated, otherwise the holder)."""
    _valid_id(_VOUCHER_ID_RE, voucher_id, "voucher")
    body = await parse_body(request, VoucherRedeemRequest)
    key = f"{VOUCHER_PREFIX}{voucher_id}"
    async with exclusive(redis, f"voucher:{voucher_id}"):
        voucher = await _load(redis, key, Voucher)
        if voucher is None:
            raise _not_found("voucher")
        _require_record_network(voucher.network, net)
        if voucher.status != "active":
            raise _not_active()
        covenant_id = _b(voucher.covenant_id)
        holder = _b(voucher.holder_pubkey)
        transfer: cov.VoucherTransfer | None = None
        if voucher.delegation is not None:
            delegation = voucher.delegation
            transfer = cov.VoucherTransfer(
                covenant_id=covenant_id,
                holder_pubkey=holder,
                sub_agent_pubkey=_b(delegation.sub_agent_pubkey),
                cap_sompi=delegation.cap_sompi,
                signature=_b(delegation.holder_sig),
                digest=_b(delegation.digest),
            )
        redemption = await _crypto(
            cov.verify_voucher_redemption,
            **_gate(net),
            covenant_id=covenant_id,
            holder_pubkey=holder,
            redeemer_pubkey=_b(body.redeemer_pubkey),
            sequence=body.sequence,
            amount_sompi=body.amount_sompi,
            signature=_b(body.redeemer_sig),
            transfer=transfer,
            voucher_value_sompi=voucher.amount_sompi,
            active_redeemer_pubkey=_b(voucher.active_redeemer_pubkey),
        )
        now = _iso(_now())
        voucher.status = "redeemed"
        voucher.redemption = Redemption(
            redeemer_pubkey=body.redeemer_pubkey,
            delegated=redemption.delegated,
            sequence=redemption.sequence,
            amount_sompi=redemption.amount_sompi,
            redeemer_sig=body.redeemer_sig,
            digest=redemption.digest.hex(),
            figures=CloseFigures.of(redemption.figures),
            redeemed_at=now,
        )
        voucher.updated_at = now
        await redis.set(key, voucher.model_dump_json(), ex=_ttl_left(voucher.expires_at))
    return _json(voucher)


@router.get("/vouchers/{voucher_id}", dependencies=[read_limit])
async def voucher_get(voucher_id: str, redis: Annotated[Redis, Depends(get_redis)]) -> JSONResponse:
    _valid_id(_VOUCHER_ID_RE, voucher_id, "voucher")
    voucher = await _load(redis, f"{VOUCHER_PREFIX}{voucher_id}", Voucher)
    if voucher is None:
        raise _not_found("voucher")
    return _json(voucher)
