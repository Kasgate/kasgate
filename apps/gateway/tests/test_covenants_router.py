"""Gateway covenant API (KCOS-17, testnet-10): streaming vaults, node staking vaults, compute credit vouchers.

Every signature in these tests is a real BIP-340 Schnorr signature over a digest that the tests also derive
independently with hashlib (the exact tags and layouts shared with 02), so the router, the shim and the spec agree.
"""

import asyncio
import hashlib
import json
import sys
import types
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import fakeredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError

from app import covenants_router as cr
from app.bip340 import public_key_from_secret, sign_schnorr
from app.covenants_router import (
    COVENANTS,
    COVENANTS_SOURCE,
    STAKING_INDEX_ACTIVE,
    STAKING_INDEX_ALL,
    STAKING_INDEX_SLASHABLE,
    CovenantsApi,
    equivocation_digest,
    get_covenants_api,
    get_covenants_network,
    is_xonly_point,
    load_covenants,
    registration_digest_staking,
    registration_digest_streaming,
    registration_digest_voucher,
    release_if_equal,
    streaming_batch_digest,
    voucher_redemption_digest,
    voucher_transfer_digest,
)
from app.deps import get_redis
from app.main import create_app
from tests.conftest import SettingsOverride

CAPACITY = 500_000_000
STAKE = 1_000_000_000
UNBOND = 36_000
VOUCHER_AMOUNT = 20_000_000
U64_MAX = 2**64 - 1


# ---------------------------------------------------------------- independent reference digests (hashlib only)


def _th(tag: str, message: bytes) -> bytes:
    tag_hash = hashlib.sha256(tag.encode("utf-8")).digest()
    return hashlib.sha256(tag_hash + tag_hash + message).digest()


def _le(value: int) -> bytes:
    return value.to_bytes(8, "little")


def ref_streaming(cov: bytes, sequence: int, batch_calls: int, settled: int) -> bytes:
    return _th("KasGate-Streaming-Vault-v1", b"\x02" + cov + _le(sequence) + _le(batch_calls) + _le(settled))


def ref_equivocation(cov: bytes, epoch: bytes, payload: bytes) -> bytes:
    return _th("KasGate-Node-Stake-Equivocation-v1", b"\x02" + cov + epoch + payload)


def ref_transfer(cov: bytes, hop: int, from_pk: bytes, to_pk: bytes) -> bytes:
    return _th("KasGate-Compute-Voucher-Transfer-v1", b"\x02" + cov + _le(hop) + from_pk + to_pk)


def ref_redeem(cov: bytes, hop: int, holder: bytes, seller: bytes, amount: int) -> bytes:
    return _th("KasGate-Compute-Voucher-v1", b"\x02" + cov + _le(hop) + holder + seller + _le(amount))


# ---------------------------------------------------------------- keys and signing


@dataclass(frozen=True)
class Key:
    secret: bytes
    pub: bytes

    @property
    def hex(self) -> str:
        return self.pub.hex()

    def sign(self, digest: bytes) -> str:
        return sign_schnorr(digest, self.secret, b"\x07" * 32).hex()


def make_key(byte: int) -> Key:
    secret = bytes([byte]) * 32
    return Key(secret, public_key_from_secret(secret))


BUYER, SELLER, NODE, ISSUER, HOLDER_A, HOLDER_B, HOLDER_C, OTHER = (make_key(b) for b in range(0x21, 0x29))


def cov(label: str) -> bytes:
    return hashlib.sha256(f"covenant:{label}".encode()).digest()


def sigs_equal_length(value: str) -> bool:
    return len(value) == 128


# ---------------------------------------------------------------- harness


class BrokenRedis:
    """Every command fails the way an unreachable Redis does."""

    def __getattr__(self, name: str) -> Callable[..., Any]:
        async def fail(*_args: Any, **_kwargs: Any) -> Any:
            raise RedisConnectionError("redis down")

        return fail

    def pipeline(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RedisConnectionError("redis down")


@dataclass
class Harness:
    app: FastAPI
    client: httpx.AsyncClient
    redis: Any

    async def post(self, path: str, body: Any) -> httpx.Response:
        return await self.client.post(path, content=json.dumps(body), headers={"content-type": "application/json"})

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(path)

    # streaming
    def stream_body(self, label: str = "s", *, capacity: int = CAPACITY, **over: Any) -> dict[str, Any]:
        cid = cov(label)
        digest = registration_digest_streaming(cid, BUYER.pub, SELLER.pub, capacity)
        body = {
            "buyer_pubkey": BUYER.hex,
            "seller_pubkey": SELLER.hex,
            "covenant_id": cid.hex(),
            "capacity_sompi": capacity,
            "buyer_sig": BUYER.sign(digest),
        }
        body.update(over)
        return body

    async def stream(self, label: str = "s", **over: Any) -> dict[str, Any]:
        response = await self.post("/v1/covenants/streaming/register", self.stream_body(label, **over))
        assert response.status_code == 201, response.text
        return dict(response.json())

    def batch_body(
        self, label: str, sequence: int, calls: int, settled: int, /, key: Key = BUYER, **over: Any
    ) -> dict[str, Any]:
        body = {
            "sequence": sequence,
            "batch_calls": calls,
            "settled_sompi": settled,
            "voucher_sig": key.sign(ref_streaming(cov(label), sequence, calls, settled)),
        }
        body.update(over)
        return body

    async def batch(self, vault_id: str, label: str, sequence: int, calls: int, settled: int) -> httpx.Response:
        return await self.post(
            f"/v1/covenants/streaming/{vault_id}/batch", self.batch_body(label, sequence, calls, settled)
        )

    # staking
    def stake_body(
        self, label: str = "k", *, slug: str = "node-one", stake: int = STAKE, unbond: int = UNBOND, **over: Any
    ) -> dict[str, Any]:
        cid = cov(label)
        digest = registration_digest_staking(cid, NODE.pub, slug, stake, unbond)
        body = {
            "node_pubkey": NODE.hex,
            "node_slug": slug,
            "covenant_id": cid.hex(),
            "stake_sompi": stake,
            "unbond_age_daa": unbond,
            "node_sig": NODE.sign(digest),
        }
        body.update(over)
        return body

    async def stake(self, label: str = "k", **over: Any) -> dict[str, Any]:
        response = await self.post("/v1/covenants/staking/register", self.stake_body(label, **over))
        assert response.status_code == 201, response.text
        return dict(response.json())

    def slash_body(
        self, label: str, epoch: bytes, a: bytes, b: bytes, key_a: Key = NODE, key_b: Key = NODE
    ) -> dict[str, Any]:
        cid = cov(label)
        return {
            "epoch_hash": epoch.hex(),
            "payload_a": a.hex(),
            "payload_b": b.hex(),
            "sig_a": key_a.sign(ref_equivocation(cid, epoch, a)),
            "sig_b": key_b.sign(ref_equivocation(cid, epoch, b)),
        }

    # vouchers
    def issue_body(
        self,
        label: str = "v",
        *,
        holder: Key = HOLDER_A,
        amount: int = VOUCHER_AMOUNT,
        expiry: int = 1_000_000,
        **over: Any,
    ) -> dict[str, Any]:
        cid = cov(label)
        digest = registration_digest_voucher(cid, ISSUER.pub, holder.pub, amount, expiry)
        body = {
            "issuer_pubkey": ISSUER.hex,
            "holder_pubkey": holder.hex,
            "covenant_id": cid.hex(),
            "amount_sompi": amount,
            "expiry_age_daa": expiry,
            "issuer_sig": ISSUER.sign(digest),
        }
        body.update(over)
        return body

    async def issue(self, label: str = "v", **over: Any) -> dict[str, Any]:
        response = await self.post("/v1/covenants/vouchers/issue", self.issue_body(label, **over))
        assert response.status_code == 201, response.text
        return dict(response.json())

    def transfer_body(self, label: str, hop: int, frm: Key, to: Key, signer: Key | None = None) -> dict[str, Any]:
        return {
            "to_pubkey": to.hex,
            "hop": hop,
            "holder_sig": (signer or frm).sign(ref_transfer(cov(label), hop, frm.pub, to.pub)),
        }

    async def transfer(self, voucher_id: str, label: str, hop: int, frm: Key, to: Key) -> httpx.Response:
        return await self.post(f"/v1/covenants/vouchers/{voucher_id}/transfer", self.transfer_body(label, hop, frm, to))

    def redeem_body(
        self, label: str, hop: int, holder: Key, amount: int = VOUCHER_AMOUNT, seller: Key = SELLER
    ) -> dict[str, Any]:
        return {
            "seller_pubkey": seller.hex,
            "amount_sompi": amount,
            "holder_sig": holder.sign(ref_redeem(cov(label), hop, holder.pub, seller.pub, amount)),
        }

    async def redeem(
        self, voucher_id: str, label: str, hop: int, holder: Key, amount: int = VOUCHER_AMOUNT
    ) -> httpx.Response:
        return await self.post(
            f"/v1/covenants/vouchers/{voucher_id}/redeem", self.redeem_body(label, hop, holder, amount)
        )


@pytest_asyncio.fixture(loop_scope="session")
async def cov_redis() -> AsyncIterator[Any]:
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    yield client
    await client.aclose()


@pytest_asyncio.fixture(loop_scope="session")
async def h(cov_redis: Any, override_settings: SettingsOverride) -> AsyncIterator[Harness]:
    override_settings(rl_unpaid_proxy_per_minute=100_000)
    application = create_app()
    application.state.redis = cov_redis
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://gateway.test"
    ) as client:
        yield Harness(application, client, cov_redis)
    application.dependency_overrides.clear()


def assert_no_store(response: httpx.Response) -> None:
    assert response.headers["cache-control"] == "no-store"


def error_of(response: httpx.Response) -> str:
    assert_no_store(response)
    return str(response.json()["error"])


# ---------------------------------------------------------------- params, TN10 guard, Redis failure


async def test_params_report_tn10_kas_only_defaults(h: Harness) -> None:
    response = await h.get("/v1/covenants/params")
    assert response.status_code == 200
    assert_no_store(response)
    body = response.json()
    assert body["network"] == "kaspa:testnet-10"
    assert body["mainnet_enabled"] is False
    assert body["asset"] == "KAS"
    assert body["min_stake_sompi"] == 1_000_000_000
    assert body["unbond_age_daa"] == 36_000
    assert body["streaming_timeout_age_daa"] == 864_000
    assert body["min_out_sompi"] == 20_000_000
    assert body["voucher_model"] == "covenant-bound-kas"
    assert body["contracts"]["source"] == COVENANTS_SOURCE
    assert body["domain_tags"]["streaming_batch"] == "KasGate-Streaming-Vault-v1"
    assert body["domain_tags"]["equivocation"] == "KasGate-Node-Stake-Equivocation-v1"
    assert body["domain_tags"]["voucher_transfer"] == "KasGate-Compute-Voucher-Transfer-v1"
    assert body["domain_tags"]["voucher_redemption"] == "KasGate-Compute-Voucher-v1"
    text = json.dumps(body).lower()
    assert "rwa" not in text
    assert "mainnet-" not in text


ALL_ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/v1/covenants/params", None),
    ("POST", "/v1/covenants/streaming/register", {}),
    ("POST", "/v1/covenants/streaming/cvs_" + "0" * 32 + "/batch", {}),
    ("GET", "/v1/covenants/streaming/cvs_" + "0" * 32, None),
    ("POST", "/v1/covenants/staking/register", {}),
    ("POST", "/v1/covenants/staking/cvk_" + "0" * 32 + "/slash-proof", {}),
    ("GET", "/v1/covenants/staking", None),
    ("GET", "/v1/covenants/staking/cvk_" + "0" * 32, None),
    ("POST", "/v1/covenants/vouchers/issue", {}),
    ("POST", "/v1/covenants/vouchers/cvv_" + "0" * 32 + "/transfer", {}),
    ("POST", "/v1/covenants/vouchers/cvv_" + "0" * 32 + "/redeem", {}),
    ("GET", "/v1/covenants/vouchers/cvv_" + "0" * 32, None),
]


@pytest.mark.parametrize(("method", "path", "body"), ALL_ROUTES)
async def test_every_endpoint_refuses_mainnet(h: Harness, method: str, path: str, body: Any) -> None:
    h.app.dependency_overrides[get_covenants_network] = lambda: "kaspa:mainnet"
    response = await (h.post(path, body) if method == "POST" else h.get(path))
    assert response.status_code == 403
    assert error_of(response) == "covenants_testnet_only"
    assert await h.redis.dbsize() == 0


async def test_mainnet_refusal_happens_before_body_is_read_or_state_touched(h: Harness) -> None:
    h.app.dependency_overrides[get_covenants_network] = lambda: "kaspa:testnet-11"
    response = await h.post("/v1/covenants/streaming/register", h.stream_body())
    assert response.status_code == 403
    assert await h.redis.dbsize() == 0


@pytest.mark.parametrize(("method", "path", "body"), [r for r in ALL_ROUTES if r[0] == "GET" and "params" not in r[1]])
async def test_state_gets_return_503_when_redis_is_down(h: Harness, method: str, path: str, body: Any) -> None:
    h.app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    response = await h.get(path)
    assert response.status_code == 503
    assert error_of(response) in {"redis_unavailable", "service_unavailable"}


@pytest.mark.parametrize("rate_limited", [True, False])
async def test_writes_return_503_when_redis_is_down(
    h: Harness, override_settings: SettingsOverride, rate_limited: bool
) -> None:
    if not rate_limited:
        override_settings(rate_limit_enabled="false")
    h.app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    for path, body in [
        ("/v1/covenants/streaming/register", h.stream_body()),
        ("/v1/covenants/staking/register", h.stake_body()),
        ("/v1/covenants/vouchers/issue", h.issue_body()),
        ("/v1/covenants/streaming/cvs_" + "0" * 32 + "/batch", h.batch_body("s", 1, 1, 1)),
        ("/v1/covenants/vouchers/cvv_" + "0" * 32 + "/transfer", h.transfer_body("v", 1, HOLDER_A, HOLDER_B)),
        ("/v1/covenants/vouchers/cvv_" + "0" * 32 + "/redeem", h.redeem_body("v", 0, HOLDER_A)),
        (
            "/v1/covenants/staking/cvk_" + "0" * 32 + "/slash-proof",
            h.slash_body("k", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32),
        ),
    ]:
        response = await h.post(path, body)
        assert response.status_code == 503, path
        assert error_of(response) in {"redis_unavailable", "service_unavailable"}


async def test_params_work_without_redis(h: Harness) -> None:
    h.app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    assert (await h.get("/v1/covenants/params")).status_code == 200


async def test_writes_are_rate_limited_per_ip(h: Harness, override_settings: SettingsOverride) -> None:
    override_settings(rl_unpaid_proxy_per_minute=2)
    codes = [(await h.post("/v1/covenants/streaming/register", {})).status_code for _ in range(3)]
    assert codes == [422, 422, 429]
    limited = await h.post("/v1/covenants/streaming/register", {})
    assert_no_store(limited)


async def test_corrupt_record_is_503_not_500(h: Harness) -> None:
    key = cr.STREAMING_PREFIX + "cvs_" + "a" * 32
    await h.redis.set(key, "{not json")
    response = await h.get("/v1/covenants/streaming/cvs_" + "a" * 32)
    assert response.status_code == 503
    assert error_of(response) == "state_unavailable"


@pytest.mark.parametrize(
    "path",
    [
        "/v1/covenants/streaming/nope",
        "/v1/covenants/streaming/cvs_" + "A" * 32,
        "/v1/covenants/streaming/cvk_" + "0" * 32,
        "/v1/covenants/staking/cvs_" + "0" * 32,
        "/v1/covenants/vouchers/cvv_" + "0" * 31,
    ],
)
async def test_malformed_or_unknown_ids_are_404(h: Harness, path: str) -> None:
    response = await h.get(path)
    assert response.status_code == 404
    assert_no_store(response)


# ---------------------------------------------------------------- request hardening


async def test_oversized_body_is_413_with_and_without_content_length(h: Harness) -> None:
    big = json.dumps({"pad": "x" * (cr.MAX_BODY_BYTES + 10)})
    declared = await h.client.post("/v1/covenants/streaming/register", content=big)
    assert declared.status_code == 413
    assert error_of(declared) == "payload_too_large"

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(cr.MAX_BODY_BYTES // 1024 + 2):
            yield b" " * 1024

    chunked = await h.client.post("/v1/covenants/vouchers/issue", content=chunks())
    assert chunked.status_code == 413


async def test_oversized_body_rejected_on_every_post(h: Harness) -> None:
    big = "[" + ",".join(["1"] * cr.MAX_BODY_BYTES) + "]"
    for _method, path, body in ALL_ROUTES:
        if body is None:
            continue
        response = await h.client.post(path, content=big)
        assert response.status_code in {413, 404}, path


@pytest.mark.parametrize(
    "raw",
    [b"[" * 200_000, b'{"a":' * 100_000, b"{not json", b"\xff\xfe", b'{"capacity_sompi": NaN}', b'{"a": Infinity}'],
)
async def test_deeply_nested_or_malformed_json_is_400(h: Harness, raw: bytes) -> None:
    if len(raw) > cr.MAX_BODY_BYTES:
        raw = raw[: cr.MAX_BODY_BYTES]
    response = await h.client.post("/v1/covenants/streaming/register", content=raw)
    assert response.status_code == 400
    assert error_of(response) == "invalid_json"


async def test_recursion_error_inside_json_loads_is_400(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(cr.json, "loads", boom)
    response = await h.post("/v1/covenants/vouchers/issue", {})
    assert response.status_code == 400


@pytest.mark.parametrize("payload", [[], "x", 5, None])
async def test_non_object_body_is_422(h: Harness, payload: Any) -> None:
    response = await h.post("/v1/covenants/streaming/register", payload)
    assert response.status_code == 422


async def test_extra_fields_are_rejected(h: Harness) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(extra_field=1))
    assert response.status_code == 422
    assert "extra_field" in response.json()["message"]


@pytest.mark.parametrize("value", ["500000000", 500_000_000.0, True, -1, U64_MAX + 1, None])
async def test_integers_are_strict_u64(h: Harness, value: Any) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(capacity_sompi=value))
    assert response.status_code == 422
    assert error_of(response) == "invalid_request"


@pytest.mark.parametrize("field", ["buyer_pubkey", "seller_pubkey", "covenant_id", "buyer_sig"])
@pytest.mark.parametrize("bad", ["", "zz", "ab" * 31, "ab" * 33, "0x" + "ab" * 32, "ab" * 32 + " ", 5, None])
async def test_hex_fields_have_exact_lengths(h: Harness, field: str, bad: Any) -> None:
    if field == "buyer_sig" and bad == "ab" * 32:
        pytest.skip("32 bytes is invalid for a signature and covered by the parametrized list")
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(**{field: bad}))
    assert response.status_code == 422


async def test_pubkey_must_be_a_curve_point(h: Harness) -> None:
    off_curve = next(x for x in range(1, 200) if not is_xonly_point(x))
    response = await h.post(
        "/v1/covenants/streaming/register", h.stream_body(seller_pubkey=off_curve.to_bytes(32, "big").hex())
    )
    assert response.status_code == 422
    assert "public key" in response.json()["message"]
    assert not is_xonly_point(0)
    assert not is_xonly_point(2**256 - 1)


async def test_uppercase_hex_is_normalised_to_lowercase(h: Harness) -> None:
    body = h.stream_body()
    body["covenant_id"] = body["covenant_id"].upper()
    body["buyer_sig"] = body["buyer_sig"].upper()
    vault = await h.post("/v1/covenants/streaming/register", body)
    assert vault.status_code == 201
    assert vault.json()["covenant_id"] == cov("s").hex()
    again = await h.post("/v1/covenants/streaming/register", h.stream_body())
    assert again.status_code == 409


# ---------------------------------------------------------------- streaming vaults


async def test_streaming_register_returns_active_vault(h: Harness) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body())
    assert response.status_code == 201
    assert_no_store(response)
    vault = response.json()
    assert vault["vault_id"].startswith("cvs_")
    assert vault["status"] == "active"
    assert vault["network"] == "kaspa:testnet-10"
    assert vault["asset"] == "KAS"
    assert (vault["last_sequence"], vault["last_batch_calls"], vault["last_settled_sompi"]) == (0, 0, 0)
    assert vault["capacity_sompi"] == CAPACITY
    assert vault["buyer_pubkey"] == BUYER.hex
    assert vault["seller_pubkey"] == SELLER.hex
    fetched = await h.get(f"/v1/covenants/streaming/{vault['vault_id']}")
    assert fetched.status_code == 200
    assert fetched.json() == vault
    assert_no_store(fetched)


async def test_streaming_register_rejects_bad_signature_and_does_not_claim_the_covenant(h: Harness) -> None:
    forged = h.stream_body(
        buyer_sig=OTHER.sign(registration_digest_streaming(cov("s"), BUYER.pub, SELLER.pub, CAPACITY))
    )
    response = await h.post("/v1/covenants/streaming/register", forged)
    assert response.status_code == 401
    assert error_of(response) == "invalid_signature"
    assert (await h.post("/v1/covenants/streaming/register", h.stream_body())).status_code == 201


@pytest.mark.parametrize(
    "tamper",
    [
        {"capacity_sompi": CAPACITY + 1},
        {"seller_pubkey": OTHER.hex},
        {"covenant_id": cov("other").hex()},
        {"buyer_pubkey": OTHER.hex},
    ],
)
async def test_streaming_registration_signature_binds_every_parameter(h: Harness, tamper: dict[str, Any]) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(**tamper))
    assert response.status_code == 401


async def test_streaming_register_rejects_wrong_domain_signature(h: Harness) -> None:
    wrong = BUYER.sign(ref_streaming(cov("s"), 1, 1, CAPACITY))
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(buyer_sig=wrong))
    assert response.status_code == 401


async def test_streaming_register_rejects_low_capacity(h: Harness) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(capacity=CAPACITY - 1))
    assert response.status_code == 422
    assert error_of(response) == "capacity_too_low"
    assert (await h.post("/v1/covenants/streaming/register", h.stream_body("max", capacity=U64_MAX))).status_code == 201


async def test_streaming_register_rejects_buyer_equal_seller(h: Harness) -> None:
    cid = cov("s")
    sig = BUYER.sign(registration_digest_streaming(cid, BUYER.pub, BUYER.pub, CAPACITY))
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(seller_pubkey=BUYER.hex, buyer_sig=sig))
    assert response.status_code == 422


async def test_streaming_duplicate_covenant_id_is_409_including_a_race(h: Harness) -> None:
    await h.stream("dup")
    again = await h.post("/v1/covenants/streaming/register", h.stream_body("dup"))
    assert again.status_code == 409
    assert error_of(again) == "covenant_id_registered"
    results = await asyncio.gather(
        *(h.post("/v1/covenants/streaming/register", h.stream_body("race")) for _ in range(4))
    )
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409]


async def test_streaming_batch_happy_path_and_digest_matches_spec(h: Harness) -> None:
    vault = await h.stream("b")
    assert streaming_batch_digest(cov("b"), 3, 2, 7) == ref_streaming(cov("b"), 3, 2, 7)
    response = await h.batch(vault["vault_id"], "b", 1, 2, 1_000)
    assert response.status_code == 200
    assert_no_store(response)
    state = response.json()
    assert (state["last_sequence"], state["last_batch_calls"], state["last_settled_sompi"]) == (1, 2, 1_000)
    assert state["latest_voucher_sig"] == h.batch_body("b", 1, 2, 1_000)["voucher_sig"]
    second = await h.batch(vault["vault_id"], "b", 5, 2, 1_000)
    assert second.status_code == 200
    assert second.json()["last_sequence"] == 5
    last = await h.batch(vault["vault_id"], "b", 6, 9, CAPACITY)
    assert last.status_code == 200
    assert (await h.get(f"/v1/covenants/streaming/{vault['vault_id']}")).json() == last.json()


@pytest.mark.parametrize(
    ("first", "second", "error"),
    [
        ((5, 5, 500), (4, 6, 600), "sequence_not_increasing"),
        ((5, 5, 500), (5, 6, 600), "sequence_not_increasing"),
        ((5, 5, 500), (6, 6, 499), "settled_regression"),
        ((5, 5, 500), (6, 4, 600), "batch_calls_regression"),
        ((5, 5, 500), (6, 5, CAPACITY + 1), "over_capacity"),
    ],
)
async def test_streaming_batch_enforces_monotonicity_and_capacity(
    h: Harness, first: tuple[int, int, int], second: tuple[int, int, int], error: str
) -> None:
    vault_id = (await h.stream("m"))["vault_id"]
    assert (await h.batch(vault_id, "m", *first)).status_code == 200
    response = await h.batch(vault_id, "m", *second)
    assert response.status_code == 409
    assert error_of(response) == error
    state = (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()
    assert (state["last_sequence"], state["last_batch_calls"], state["last_settled_sompi"]) == first


async def test_streaming_batch_equal_settled_and_calls_are_allowed(h: Harness) -> None:
    vault_id = (await h.stream("eq"))["vault_id"]
    assert (await h.batch(vault_id, "eq", 1, 3, 100)).status_code == 200
    assert (await h.batch(vault_id, "eq", 2, 3, 100)).status_code == 200


async def test_streaming_batch_rejects_bad_signatures(h: Harness) -> None:
    vault_id = (await h.stream("sig"))["vault_id"]
    path = f"/v1/covenants/streaming/{vault_id}/batch"
    bad = [
        h.batch_body("sig", 1, 1, 10, key=SELLER),  # the seller cannot sign for the buyer
        h.batch_body("sig", 1, 1, 10, key=OTHER),
        h.batch_body("sig", 1, 1, 10, settled_sompi=11),  # signature over different values
        h.batch_body("sig", 1, 1, 10, sequence=2),
        h.batch_body("sig", 1, 1, 10, batch_calls=2),
        h.batch_body("other-cov", 1, 1, 10),  # signed for another covenant
        h.batch_body("sig", 1, 1, 10, voucher_sig="00" * 64),
    ]
    for body in bad:
        response = await h.post(path, body)
        assert response.status_code == 401, body
        assert error_of(response) == "invalid_signature"
    state = (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()
    assert state["last_sequence"] == 0


async def test_streaming_batch_validation_and_unknown_vault(h: Harness) -> None:
    vault_id = (await h.stream("val"))["vault_id"]
    path = f"/v1/covenants/streaming/{vault_id}/batch"
    for over in ({"batch_calls": 0}, {"sequence": 0}, {"settled_sompi": -1}, {"settled_sompi": U64_MAX + 1}):
        assert (await h.post(path, h.batch_body("val", 1, 1, 1, **over))).status_code == 422, over
    ghost = "/v1/covenants/streaming/cvs_" + "1" * 32 + "/batch"
    missing = await h.post(ghost, h.batch_body("val", 1, 1, 1))
    assert missing.status_code == 404
    assert error_of(missing) == "vault_not_found"
    assert (await h.get("/v1/covenants/streaming/cvs_" + "1" * 32)).status_code == 404


async def test_streaming_concurrent_same_sequence_has_one_winner(h: Harness) -> None:
    vault_id = (await h.stream("race"))["vault_id"]
    results = await asyncio.gather(*(h.batch(vault_id, "race", 1, 1, 100 + i) for i in range(6)))
    assert sorted(r.status_code for r in results).count(200) == 1
    assert all(r.status_code in {200, 409} for r in results)
    state = (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()
    assert state["last_sequence"] == 1
    winners = [r for r in results if r.status_code == 200]
    assert state["last_settled_sompi"] == winners[0].json()["last_settled_sompi"]
    assert await h.redis.keys(cr.LOCK_PREFIX + "*") == []


async def test_streaming_concurrent_increasing_batches_never_regress(h: Harness) -> None:
    vault_id = (await h.stream("race2"))["vault_id"]
    results = await asyncio.gather(*(h.batch(vault_id, "race2", i, i, i * 10) for i in range(1, 9)))
    assert any(r.status_code == 200 for r in results)
    state = (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()
    accepted = [r.json()["last_sequence"] for r in results if r.status_code == 200]
    assert state["last_sequence"] == max(accepted)
    assert state["last_settled_sompi"] == state["last_sequence"] * 10


# ---------------------------------------------------------------- staking vaults


async def test_staking_register_returns_active_vault_and_indexes_it(h: Harness) -> None:
    response = await h.post("/v1/covenants/staking/register", h.stake_body())
    assert response.status_code == 201
    assert_no_store(response)
    vault = response.json()
    assert vault["vault_id"].startswith("cvk_")
    assert vault["status"] == "active"
    assert vault["node_slug"] == "node-one"
    assert vault["fraud_proof"] is None
    assert vault["stake_sompi"] == STAKE
    assert vault["asset"] == "KAS"
    assert await h.redis.zscore(STAKING_INDEX_ALL, vault["vault_id"]) is not None
    assert await h.redis.zscore(STAKING_INDEX_ACTIVE, vault["vault_id"]) is not None
    assert await h.redis.zscore(STAKING_INDEX_SLASHABLE, vault["vault_id"]) is None
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json() == vault


async def test_staking_register_rejections(h: Harness) -> None:
    path = "/v1/covenants/staking/register"
    low_stake = await h.post(path, h.stake_body(stake=STAKE - 1))
    assert (low_stake.status_code, error_of(low_stake)) == (422, "stake_too_low")
    low_unbond = await h.post(path, h.stake_body(unbond=UNBOND - 1))
    assert (low_unbond.status_code, error_of(low_unbond)) == (422, "unbond_age_too_low")
    forged = await h.post(
        path,
        h.stake_body(node_sig=OTHER.sign(registration_digest_staking(cov("k"), NODE.pub, "node-one", STAKE, UNBOND))),
    )
    assert (forged.status_code, error_of(forged)) == (401, "invalid_signature")
    for slug in ["", "UPPER", "has space", "-lead", "trail-", "a/b", "a" * 65, "../x", "ünï", "a\nb", 5, None]:
        response = await h.post(path, h.stake_body(node_slug=slug))
        assert response.status_code == 422, repr(slug)
    assert (await h.post(path, h.stake_body("good", slug="a"))).status_code == 201
    assert (await h.post(path, h.stake_body("good64", slug="a" * 64))).status_code == 201


@pytest.mark.parametrize(
    "tamper",
    [{"stake_sompi": STAKE + 1}, {"unbond_age_daa": UNBOND + 1}, {"node_slug": "node-two"}, {"node_pubkey": OTHER.hex}],
)
async def test_staking_registration_signature_binds_every_parameter(h: Harness, tamper: dict[str, Any]) -> None:
    assert (await h.post("/v1/covenants/staking/register", h.stake_body(**tamper))).status_code == 401


async def test_staking_duplicate_covenant_id_is_409_and_not_indexed_twice(h: Harness) -> None:
    await h.stake("dup")
    again = await h.post("/v1/covenants/staking/register", h.stake_body("dup"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    assert await h.redis.zcard(STAKING_INDEX_ALL) == 1
    results = await asyncio.gather(*(h.post("/v1/covenants/staking/register", h.stake_body("race")) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409]
    assert await h.redis.zcard(STAKING_INDEX_ALL) == 2


async def test_covenant_id_namespaces_are_per_product(h: Harness) -> None:
    await h.stream("shared")
    assert (await h.post("/v1/covenants/staking/register", h.stake_body("shared"))).status_code == 201
    assert (await h.post("/v1/covenants/vouchers/issue", h.issue_body("shared"))).status_code == 201


async def test_slash_proof_marks_vault_slashable_and_returns_bundle(h: Harness) -> None:
    vault = await h.stake("slash")
    epoch, a, b = b"\x10" * 32, b"\x11" * 32, b"\x12" * 32
    assert equivocation_digest(cov("slash"), epoch, a) == ref_equivocation(cov("slash"), epoch, a)
    body = h.slash_body("slash", epoch, a, b)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", body)
    assert response.status_code == 200
    assert_no_store(response)
    state = response.json()
    assert state["status"] == "slashable"
    proof = state["fraud_proof"]
    assert proof["verified"] is True
    assert {k: proof[k] for k in ("epoch_hash", "payload_a", "payload_b", "sig_a", "sig_b")} == body
    assert proof["digest_a"] == ref_equivocation(cov("slash"), epoch, a).hex()
    assert proof["digest_b"] == ref_equivocation(cov("slash"), epoch, b).hex()
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json() == state
    assert await h.redis.zscore(STAKING_INDEX_ACTIVE, vault["vault_id"]) is None
    assert await h.redis.zscore(STAKING_INDEX_SLASHABLE, vault["vault_id"]) is not None
    assert await h.redis.zscore(STAKING_INDEX_ALL, vault["vault_id"]) is not None


async def test_slash_proof_is_permissionless(h: Harness) -> None:
    vault = await h.stake("perm")
    # No credentials of any kind: the proof is the authorisation.
    response = await h.client.post(
        f"/v1/covenants/staking/{vault['vault_id']}/slash-proof",
        content=json.dumps(h.slash_body("perm", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)),
        headers={"authorization": ""},
    )
    assert response.status_code == 200


async def test_slash_proof_rejects_identical_payloads(h: Harness) -> None:
    vault = await h.stake("same")
    body = h.slash_body("same", b"\x01" * 32, b"\x02" * 32, b"\x02" * 32)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", body)
    assert (response.status_code, error_of(response)) == (422, "identical_payloads")
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()["status"] == "active"


async def test_slash_proof_rejects_bad_signatures(h: Harness) -> None:
    vault = await h.stake("badsig")
    path = f"/v1/covenants/staking/{vault['vault_id']}/slash-proof"
    epoch, a, b = b"\x01" * 32, b"\x02" * 32, b"\x03" * 32
    good = h.slash_body("badsig", epoch, a, b)
    wrong_epoch = h.slash_body("badsig", b"\x09" * 32, a, b)
    cases = {
        "sig_a by another key": h.slash_body("badsig", epoch, a, b, key_a=OTHER),
        "sig_b by another key": h.slash_body("badsig", epoch, a, b, key_b=OTHER),
        "both by another key": h.slash_body("badsig", epoch, a, b, key_a=OTHER, key_b=OTHER),
        "swapped sigs": {**good, "sig_a": good["sig_b"], "sig_b": good["sig_a"]},
        "one sig reused": {**good, "sig_b": good["sig_a"]},
        "epoch mismatch": {**good, "sig_b": wrong_epoch["sig_b"]},
        "zero sig": {**good, "sig_a": "00" * 64},
        "signed for another covenant": {
            **good,
            **{k: h.slash_body("elsewhere", epoch, a, b)[k] for k in ("sig_a", "sig_b")},
        },
    }
    for name, body in cases.items():
        response = await h.post(path, body)
        assert response.status_code == 401, name
        assert error_of(response) == "invalid_signature", name
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()["status"] == "active"


async def test_slash_proof_for_a_different_nodes_vault_fails(h: Harness) -> None:
    vault = await h.stake("victim")
    attacker_body = h.slash_body("victim", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32, key_a=OTHER, key_b=OTHER)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", attacker_body)
    assert response.status_code == 401


async def test_double_slash_is_409_and_keeps_the_original_proof(h: Harness) -> None:
    vault = await h.stake("double")
    path = f"/v1/covenants/staking/{vault['vault_id']}/slash-proof"
    first = await h.post(path, h.slash_body("double", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32))
    assert first.status_code == 200
    second = await h.post(path, h.slash_body("double", b"\x07" * 32, b"\x08" * 32, b"\x09" * 32))
    assert (second.status_code, error_of(second)) == (409, "already_slashable")
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()["fraud_proof"] == first.json()[
        "fraud_proof"
    ]


async def test_concurrent_slash_proofs_have_one_winner(h: Harness) -> None:
    vault = await h.stake("slashrace")
    path = f"/v1/covenants/staking/{vault['vault_id']}/slash-proof"
    bodies = [h.slash_body("slashrace", bytes([i]) * 32, b"\x02" * 32, b"\x03" * 32) for i in range(1, 6)]
    results = await asyncio.gather(*(h.post(path, b) for b in bodies))
    assert sorted(r.status_code for r in results).count(200) == 1
    assert all(r.status_code in {200, 409} for r in results)
    assert await h.redis.zcard(STAKING_INDEX_SLASHABLE) == 1
    assert await h.redis.zcard(STAKING_INDEX_ACTIVE) == 0


async def test_slash_proof_validation_and_unknown_vault(h: Harness) -> None:
    vault = await h.stake("v")
    path = f"/v1/covenants/staking/{vault['vault_id']}/slash-proof"
    good = h.slash_body("v", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    for field in ("epoch_hash", "payload_a", "payload_b"):
        assert (await h.post(path, {**good, field: "ab" * 31})).status_code == 422
    for field in ("sig_a", "sig_b"):
        assert (await h.post(path, {**good, field: "ab" * 63})).status_code == 422
    assert (await h.post(path, {**good, "extra": 1})).status_code == 422
    missing = await h.post("/v1/covenants/staking/cvk_" + "2" * 32 + "/slash-proof", good)
    assert missing.status_code == 404


async def test_staking_list_filters_and_paginates(h: Harness) -> None:
    ids = [(await h.stake(f"list{i}", slug=f"node-{i}"))["vault_id"] for i in range(5)]
    await h.post(
        f"/v1/covenants/staking/{ids[1]}/slash-proof", h.slash_body("list1", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    )
    await h.post(
        f"/v1/covenants/staking/{ids[3]}/slash-proof", h.slash_body("list3", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    )
    everything = (await h.get("/v1/covenants/staking")).json()
    assert everything["total"] == 5
    assert everything["limit"] == 50
    assert everything["offset"] == 0
    assert {v["vault_id"] for v in everything["vaults"]} == set(ids)
    active = (await h.get("/v1/covenants/staking?status=active")).json()
    assert {v["vault_id"] for v in active["vaults"]} == {ids[0], ids[2], ids[4]}
    assert {v["status"] for v in active["vaults"]} == {"active"}
    slashable = (await h.get("/v1/covenants/staking?status=slashable")).json()
    assert {v["vault_id"] for v in slashable["vaults"]} == {ids[1], ids[3]}
    assert slashable["total"] == 2
    assert all(v["fraud_proof"] is not None for v in slashable["vaults"])
    page1 = (await h.get("/v1/covenants/staking?limit=2&offset=0")).json()
    page2 = (await h.get("/v1/covenants/staking?limit=2&offset=2")).json()
    page3 = (await h.get("/v1/covenants/staking?limit=2&offset=4")).json()
    paged = [v["vault_id"] for page in (page1, page2, page3) for v in page["vaults"]]
    assert sorted(paged) == sorted(ids)
    assert len(set(paged)) == 5
    assert (len(page1["vaults"]), len(page2["vaults"]), len(page3["vaults"])) == (2, 2, 1)
    assert (await h.get("/v1/covenants/staking?offset=99")).json()["vaults"] == []
    assert_no_store(await h.get("/v1/covenants/staking"))


async def test_staking_list_empty_and_bounded(h: Harness) -> None:
    empty = (await h.get("/v1/covenants/staking")).json()
    assert empty["vaults"] == []
    assert empty["total"] == 0
    assert (await h.get("/v1/covenants/staking?limit=200")).status_code == 200
    for query in (
        "limit=0",
        "limit=201",
        "limit=-1",
        "limit=abc",
        "limit=1.5",
        "offset=-1",
        "offset=100001",
        "status=bogus",
        "limit=%C2%B2",
        "limit=" + "9" * 30,
    ):
        response = await h.get("/v1/covenants/staking?" + query)
        assert response.status_code == 422, query
        assert_no_store(response)


async def test_staking_get_404(h: Harness) -> None:
    response = await h.get("/v1/covenants/staking/cvk_" + "3" * 32)
    assert (response.status_code, error_of(response)) == (404, "vault_not_found")


# ---------------------------------------------------------------- compute credit vouchers


async def test_voucher_issue_returns_active_hop_zero(h: Harness) -> None:
    response = await h.post("/v1/covenants/vouchers/issue", h.issue_body())
    assert response.status_code == 201
    assert_no_store(response)
    voucher = response.json()
    assert voucher["voucher_id"].startswith("cvv_")
    assert (voucher["hop"], voucher["status"], voucher["transfer_chain"]) == (0, "active", [])
    assert voucher["holder_pubkey"] == HOLDER_A.hex
    assert voucher["issuer_pubkey"] == ISSUER.hex
    assert voucher["voucher_model"] == "covenant-bound-kas"
    assert voucher["asset"] == "KAS"
    assert voucher["redemption"] is None
    assert (await h.get(f"/v1/covenants/vouchers/{voucher['voucher_id']}")).json() == voucher


async def test_voucher_issue_rejections(h: Harness) -> None:
    path = "/v1/covenants/vouchers/issue"
    low = await h.post(path, h.issue_body(amount=VOUCHER_AMOUNT - 1))
    assert (low.status_code, error_of(low)) == (422, "amount_too_low")
    forged = await h.post(
        path,
        h.issue_body(
            issuer_sig=OTHER.sign(
                registration_digest_voucher(cov("v"), ISSUER.pub, HOLDER_A.pub, VOUCHER_AMOUNT, 1_000_000)
            )
        ),
    )
    assert (forged.status_code, error_of(forged)) == (401, "invalid_signature")
    for expiry in (0, -1, U64_MAX + 1, "5", 1.5):
        assert (await h.post(path, {**h.issue_body(), "expiry_age_daa": expiry})).status_code == 422, expiry
    assert (await h.post(path, h.issue_body("big", amount=U64_MAX, expiry=U64_MAX))).status_code == 201


@pytest.mark.parametrize(
    "tamper",
    [
        {"amount_sompi": VOUCHER_AMOUNT + 1},
        {"expiry_age_daa": 1_000_001},
        {"holder_pubkey": HOLDER_B.hex},
        {"issuer_pubkey": OTHER.hex},
        {"covenant_id": cov("x").hex()},
    ],
)
async def test_voucher_issue_signature_binds_every_parameter(h: Harness, tamper: dict[str, Any]) -> None:
    assert (await h.post("/v1/covenants/vouchers/issue", h.issue_body(**tamper))).status_code == 401


async def test_voucher_duplicate_covenant_id_is_409(h: Harness) -> None:
    await h.issue("dup")
    again = await h.post("/v1/covenants/vouchers/issue", h.issue_body("dup"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    results = await asyncio.gather(*(h.post("/v1/covenants/vouchers/issue", h.issue_body("race")) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409]


async def test_voucher_multi_hop_transfer_chain_and_sub_agent_redeem(h: Harness) -> None:
    voucher_id = (await h.issue("hops"))["voucher_id"]
    assert voucher_transfer_digest(cov("hops"), 1, HOLDER_A.pub, HOLDER_B.pub) == ref_transfer(
        cov("hops"), 1, HOLDER_A.pub, HOLDER_B.pub
    )
    first = await h.transfer(voucher_id, "hops", 1, HOLDER_A, HOLDER_B)
    assert first.status_code == 200
    assert_no_store(first)
    assert (first.json()["hop"], first.json()["holder_pubkey"]) == (1, HOLDER_B.hex)
    second = await h.transfer(voucher_id, "hops", 2, HOLDER_B, HOLDER_C)
    assert second.status_code == 200
    state = second.json()
    assert (state["hop"], state["holder_pubkey"], state["status"]) == (2, HOLDER_C.hex, "active")
    assert [(t["hop"], t["from_pubkey"], t["to_pubkey"]) for t in state["transfer_chain"]] == [
        (1, HOLDER_A.hex, HOLDER_B.hex),
        (2, HOLDER_B.hex, HOLDER_C.hex),
    ]
    assert all(sigs_equal_length(t["holder_sig"]) for t in state["transfer_chain"])
    assert voucher_redemption_digest(cov("hops"), 2, HOLDER_C.pub, SELLER.pub, 5) == ref_redeem(
        cov("hops"), 2, HOLDER_C.pub, SELLER.pub, 5
    )
    redeemed = await h.redeem(voucher_id, "hops", 2, HOLDER_C)
    assert redeemed.status_code == 200
    final = redeemed.json()
    assert final["status"] == "redeemed"
    assert final["redemption"]["seller_pubkey"] == SELLER.hex
    assert final["redemption"]["holder_pubkey"] == HOLDER_C.hex
    assert final["redemption"]["hop"] == 2
    assert final["redemption"]["amount_sompi"] == VOUCHER_AMOUNT
    assert final["transfer_chain"] == state["transfer_chain"]
    assert (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json() == final


async def test_voucher_transfer_rejects_replayed_and_skipped_hops(h: Harness) -> None:
    voucher_id = (await h.issue("replay"))["voucher_id"]
    assert (await h.transfer(voucher_id, "replay", 1, HOLDER_A, HOLDER_B)).status_code == 200
    replay = await h.transfer(voucher_id, "replay", 1, HOLDER_A, HOLDER_B)
    assert (replay.status_code, error_of(replay)) == (409, "hop_mismatch")
    # The old holder re-signing a fresh hop 2 is not the holder any more.
    old_holder = await h.transfer(voucher_id, "replay", 2, HOLDER_A, HOLDER_C)
    assert (old_holder.status_code, error_of(old_holder)) == (401, "invalid_signature")
    for hop in (0, 3, 99, U64_MAX):
        skipped = await h.post(
            f"/v1/covenants/vouchers/{voucher_id}/transfer", h.transfer_body("replay", hop, HOLDER_B, HOLDER_C)
        )
        assert (skipped.status_code, error_of(skipped)) == (409, "hop_mismatch"), hop
    state = (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()
    assert (state["hop"], len(state["transfer_chain"])) == (1, 1)


async def test_voucher_transfer_signature_for_one_recipient_cannot_be_redirected(h: Harness) -> None:
    voucher_id = (await h.issue("redirect"))["voucher_id"]
    intended = h.transfer_body("redirect", 1, HOLDER_A, HOLDER_B)
    redirected = {**intended, "to_pubkey": OTHER.hex}
    response = await h.post(f"/v1/covenants/vouchers/{voucher_id}/transfer", redirected)
    assert response.status_code == 401
    assert (await h.post(f"/v1/covenants/vouchers/{voucher_id}/transfer", intended)).status_code == 200


async def test_voucher_self_transfer_and_bad_signatures_rejected(h: Harness) -> None:
    voucher_id = (await h.issue("selfx"))["voucher_id"]
    path = f"/v1/covenants/vouchers/{voucher_id}/transfer"
    selfie = await h.post(path, h.transfer_body("selfx", 1, HOLDER_A, HOLDER_A))
    assert (selfie.status_code, error_of(selfie)) == (422, "self_transfer")
    wrong_signer = await h.post(path, h.transfer_body("selfx", 1, HOLDER_A, HOLDER_B, signer=OTHER))
    assert (wrong_signer.status_code, error_of(wrong_signer)) == (401, "invalid_signature")
    issuer_cannot_move_it = await h.post(path, h.transfer_body("selfx", 1, HOLDER_A, HOLDER_B, signer=ISSUER))
    assert issuer_cannot_move_it.status_code == 401
    redeem_sig = h.redeem_body("selfx", 0, HOLDER_A)["holder_sig"]
    cross_domain = await h.post(path, {"to_pubkey": HOLDER_B.hex, "hop": 1, "holder_sig": redeem_sig})
    assert cross_domain.status_code == 401
    assert (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()["hop"] == 0


async def test_voucher_transfer_validation(h: Harness) -> None:
    voucher_id = (await h.issue("tv"))["voucher_id"]
    path = f"/v1/covenants/vouchers/{voucher_id}/transfer"
    good = h.transfer_body("tv", 1, HOLDER_A, HOLDER_B)
    assert (await h.post(path, {**good, "hop": "1"})).status_code == 422
    assert (await h.post(path, {**good, "hop": -1})).status_code == 422
    assert (await h.post(path, {**good, "to_pubkey": "ab" * 31})).status_code == 422
    assert (await h.post(path, {**good, "extra": 1})).status_code == 422
    assert (await h.post("/v1/covenants/vouchers/cvv_" + "4" * 32 + "/transfer", good)).status_code == 404


async def test_voucher_concurrent_double_transfer_has_one_winner(h: Harness) -> None:
    voucher_id = (await h.issue("trace"))["voucher_id"]
    path = f"/v1/covenants/vouchers/{voucher_id}/transfer"
    to_b = h.transfer_body("trace", 1, HOLDER_A, HOLDER_B)
    to_c = h.transfer_body("trace", 1, HOLDER_A, HOLDER_C)
    results = await asyncio.gather(h.post(path, to_b), h.post(path, to_c), h.post(path, to_b), h.post(path, to_c))
    assert sorted(r.status_code for r in results).count(200) == 1
    assert all(r.status_code in {200, 409} for r in results)
    state = (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()
    assert (state["hop"], len(state["transfer_chain"])) == (1, 1)
    assert state["holder_pubkey"] == state["transfer_chain"][0]["to_pubkey"]
    assert await h.redis.keys(cr.LOCK_PREFIX + "*") == []


async def test_voucher_concurrent_double_redeem_has_one_winner(h: Harness) -> None:
    voucher_id = (await h.issue("rrace"))["voucher_id"]
    results = await asyncio.gather(*(h.redeem(voucher_id, "rrace", 0, HOLDER_A) for _ in range(5)))
    assert sorted(r.status_code for r in results).count(200) == 1
    assert all(r.status_code in {200, 409} for r in results)
    assert (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()["status"] == "redeemed"


async def test_voucher_redeem_twice_and_transfer_after_redeem_are_409(h: Harness) -> None:
    voucher_id = (await h.issue("done"))["voucher_id"]
    assert (await h.redeem(voucher_id, "done", 0, HOLDER_A)).status_code == 200
    again = await h.redeem(voucher_id, "done", 0, HOLDER_A)
    assert (again.status_code, error_of(again)) == (409, "voucher_not_active")
    moved = await h.transfer(voucher_id, "done", 1, HOLDER_A, HOLDER_B)
    assert (moved.status_code, error_of(moved)) == (409, "voucher_not_active")
    state = (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()
    assert (state["status"], state["hop"], state["transfer_chain"]) == ("redeemed", 0, [])


async def test_voucher_redeem_bad_signatures_and_old_holder(h: Harness) -> None:
    voucher_id = (await h.issue("redbad"))["voucher_id"]
    path = f"/v1/covenants/vouchers/{voucher_id}/redeem"
    assert (await h.transfer(voucher_id, "redbad", 1, HOLDER_A, HOLDER_B)).status_code == 200
    old_holder = await h.post(path, h.redeem_body("redbad", 1, HOLDER_A))
    assert (old_holder.status_code, error_of(old_holder)) == (401, "invalid_signature")
    old_hop = await h.post(path, h.redeem_body("redbad", 0, HOLDER_B))  # right holder, stale hop
    assert old_hop.status_code == 401
    issuer = await h.post(path, h.redeem_body("redbad", 1, ISSUER))
    assert issuer.status_code == 401
    seller_swap = {**h.redeem_body("redbad", 1, HOLDER_B), "seller_pubkey": OTHER.hex}
    assert (await h.post(path, seller_swap)).status_code == 401
    amount_swap = {**h.redeem_body("redbad", 1, HOLDER_B, VOUCHER_AMOUNT - 1), "amount_sompi": VOUCHER_AMOUNT}
    assert (await h.post(path, amount_swap)).status_code == 401
    transfer_sig = h.transfer_body("redbad", 2, HOLDER_B, HOLDER_C)["holder_sig"]
    cross_domain = await h.post(path, {**h.redeem_body("redbad", 1, HOLDER_B), "holder_sig": transfer_sig})
    assert cross_domain.status_code == 401
    assert (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()["status"] == "active"
    assert (await h.post(path, h.redeem_body("redbad", 1, HOLDER_B))).status_code == 200


async def test_voucher_redeem_amount_rules(h: Harness) -> None:
    voucher_id = (await h.issue("amt", amount=50_000_000))["voucher_id"]
    path = f"/v1/covenants/vouchers/{voucher_id}/redeem"
    for amount in (0, 50_000_001, U64_MAX):
        response = await h.post(path, h.redeem_body("amt", 0, HOLDER_A, amount))
        assert (response.status_code, error_of(response)) == (422, "invalid_amount"), amount
    for bad in (-1, U64_MAX + 1, "5", 1.5, True):
        assert (await h.post(path, {**h.redeem_body("amt", 0, HOLDER_A), "amount_sompi": bad})).status_code == 422
    partial = await h.post(path, h.redeem_body("amt", 0, HOLDER_A, 30_000_000))
    assert partial.status_code == 200
    assert partial.json()["redemption"]["amount_sompi"] == 30_000_000
    assert partial.json()["amount_sompi"] == 50_000_000
    assert (await h.post(path, h.redeem_body("amt", 0, HOLDER_A, 20_000_000))).status_code == 409


async def test_voucher_redeem_validation_and_404(h: Harness) -> None:
    voucher_id = (await h.issue("rv"))["voucher_id"]
    good = h.redeem_body("rv", 0, HOLDER_A)
    path = f"/v1/covenants/vouchers/{voucher_id}/redeem"
    assert (await h.post(path, {**good, "seller_pubkey": "zz" * 32})).status_code == 422
    assert (await h.post(path, {**good, "extra": 1})).status_code == 422
    assert (await h.post("/v1/covenants/vouchers/cvv_" + "5" * 32 + "/redeem", good)).status_code == 404
    assert (await h.get("/v1/covenants/vouchers/cvv_" + "5" * 32)).status_code == 404


async def test_voucher_hop_limit(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cr, "MAX_TRANSFER_HOPS", 2)
    voucher_id = (await h.issue("cap"))["voucher_id"]
    keys = [HOLDER_A, HOLDER_B, HOLDER_C, OTHER]
    for hop in (1, 2):
        assert (await h.transfer(voucher_id, "cap", hop, keys[hop - 1], keys[hop])).status_code == 200
    capped = await h.transfer(voucher_id, "cap", 3, keys[2], keys[3])
    assert (capped.status_code, error_of(capped)) == (409, "max_hops_reached")


# ---------------------------------------------------------------- locking


async def test_lock_release_is_compare_and_delete(h: Harness) -> None:
    await h.redis.set("lock:x", "mine")
    assert await release_if_equal(h.redis, "lock:x", "someone-else") is False
    assert await h.redis.get("lock:x") == "mine"
    assert await release_if_equal(h.redis, "lock:x", "mine") is True
    assert await h.redis.get("lock:x") is None
    assert await release_if_equal(h.redis, "lock:x", "mine") is False


async def test_lock_release_lua_path_when_scripting_is_available() -> None:
    pytest.importorskip("lupa")
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    await client.set("k", "tok")
    assert await release_if_equal(client, "k", "other") is False
    assert await client.get("k") == "tok"
    assert await release_if_equal(client, "k", "tok") is True
    assert await client.get("k") is None
    await client.aclose()


async def test_a_held_lock_blocks_writers_and_a_stale_holder_cannot_release_it(h: Harness) -> None:
    voucher_id = (await h.issue("locked"))["voucher_id"]
    await h.redis.set(f"{cr.LOCK_PREFIX}voucher:{voucher_id}", "another-request", ex=30)
    blocked = await h.redeem(voucher_id, "locked", 0, HOLDER_A)
    assert (blocked.status_code, error_of(blocked)) == (409, "busy")
    assert await h.redis.get(f"{cr.LOCK_PREFIX}voucher:{voucher_id}") == "another-request"
    await h.redis.delete(f"{cr.LOCK_PREFIX}voucher:{voucher_id}")
    assert (await h.redeem(voucher_id, "locked", 0, HOLDER_A)).status_code == 200


async def test_lock_survives_expiry_takeover_without_being_deleted_by_the_old_holder(h: Harness) -> None:
    async with cr.exclusive(h.redis, "takeover"):
        await h.redis.set(f"{cr.LOCK_PREFIX}takeover", "new-owner")
    assert await h.redis.get(f"{cr.LOCK_PREFIX}takeover") == "new-owner"


async def test_failed_write_releases_lock(h: Harness) -> None:
    voucher_id = (await h.issue("rel"))["voucher_id"]
    bad = await h.post(f"/v1/covenants/vouchers/{voucher_id}/redeem", h.redeem_body("rel", 0, OTHER))
    assert bad.status_code == 401
    assert await h.redis.keys(cr.LOCK_PREFIX + "*") == []


# ---------------------------------------------------------------- dynamic import and shim parity


def _fake_covenants_module(**overrides: Any) -> types.ModuleType:
    module = types.ModuleType("app.covenants")
    module.calls = []  # type: ignore[attr-defined]

    def record(name: str, result: Any) -> Callable[..., Any]:
        def fn(**kwargs: Any) -> Any:
            module.calls.append((name, kwargs))  # type: ignore[attr-defined]
            return result

        return fn

    module.verify_streaming_batch_voucher = record("batch", True)  # type: ignore[attr-defined]
    module.verify_equivocation_proof = record("equivocation", True)  # type: ignore[attr-defined]
    module.verify_voucher_transfer = record("transfer", True)  # type: ignore[attr-defined]
    module.verify_voucher_redemption = record("redemption", True)  # type: ignore[attr-defined]
    module.get_covenant_params = lambda: {"contract_shas": {"streaming_vault": "ab" * 32, "bad": "xyz", "n": 5}}  # type: ignore[attr-defined]
    for name, value in overrides.items():
        setattr(module, name, value)
    return module


def test_the_shim_is_used_when_app_covenants_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "app.covenants", None)
    api = load_covenants()
    assert api.source == "shim"
    assert COVENANTS_SOURCE in {"shim", "app.covenants"}
    assert COVENANTS.source == COVENANTS_SOURCE


def test_app_covenants_is_used_when_signatures_match(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _fake_covenants_module()
    monkeypatch.setitem(sys.modules, "app.covenants", module)
    api = load_covenants()
    assert api.source == "app.covenants"
    assert api.verify_voucher_transfer is module.verify_voucher_transfer


def test_kwargs_catch_all_signatures_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _fake_covenants_module(verify_voucher_transfer=lambda **kw: True)
    monkeypatch.setitem(sys.modules, "app.covenants", module)
    assert load_covenants().source == "app.covenants"


@pytest.mark.parametrize(
    "broken",
    [
        {"verify_voucher_transfer": lambda covenant_id, hop: True},
        {"verify_streaming_batch_voucher": lambda *_a: True},
        {"get_covenant_params": None},
        {"verify_voucher_redemption": "not callable"},
    ],
)
def test_signature_mismatch_falls_back_to_the_shim(monkeypatch: pytest.MonkeyPatch, broken: dict[str, Any]) -> None:
    monkeypatch.setitem(sys.modules, "app.covenants", _fake_covenants_module(**broken))
    assert load_covenants().source == "shim"


def test_a_missing_helper_falls_back_to_the_shim(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _fake_covenants_module()
    del module.verify_equivocation_proof
    monkeypatch.setitem(sys.modules, "app.covenants", module)
    assert load_covenants().source == "shim"


def test_import_errors_inside_app_covenants_are_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing_import(name: str) -> Any:
        raise ModuleNotFoundError("No module named 'nacl'", name="nacl")

    monkeypatch.setattr(cr.importlib, "import_module", failing_import)
    with pytest.raises(ModuleNotFoundError):
        load_covenants()


async def test_the_router_calls_the_loaded_helpers_with_decoded_bytes(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _fake_covenants_module()
    monkeypatch.setitem(sys.modules, "app.covenants", module)
    h.app.dependency_overrides[get_covenants_api] = load_covenants
    vault_id = (await h.stream("dyn"))["vault_id"]
    # The fake accepts anything, so even an all-zero voucher signature passes the verifier it was handed.
    response = await h.post(
        f"/v1/covenants/streaming/{vault_id}/batch", h.batch_body("dyn", 1, 1, 5, voucher_sig="00" * 64)
    )
    assert response.status_code == 200
    name, kwargs = module.calls[-1]
    assert name == "batch"
    assert kwargs == {
        "covenant_id": cov("dyn"),
        "sequence": 1,
        "batch_calls": 1,
        "settled_sompi": 5,
        "buyer_pubkey": BUYER.pub,
        "signature": bytes(64),
    }
    stake = await h.stake("dyn")
    slash = await h.post(
        f"/v1/covenants/staking/{stake['vault_id']}/slash-proof",
        h.slash_body("dyn", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32, key_a=OTHER, key_b=OTHER),
    )
    assert slash.status_code == 200
    assert module.calls[-1][0] == "equivocation"
    assert set(module.calls[-1][1]) == {
        "covenant_id", "epoch_hash", "payload_a", "payload_b", "sig_a", "sig_b", "node_pubkey",
    }  # fmt: skip
    voucher = await h.issue("dyn")
    moved = await h.post(
        f"/v1/covenants/vouchers/{voucher['voucher_id']}/transfer",
        {"to_pubkey": HOLDER_B.hex, "hop": 1, "holder_sig": "00" * 64},
    )
    assert moved.status_code == 200
    assert module.calls[-1] == (
        "transfer",
        {
            "covenant_id": cov("dyn"),
            "hop": 1,
            "from_pubkey": HOLDER_A.pub,
            "to_pubkey": HOLDER_B.pub,
            "signature": bytes(64),
        },
    )
    redeemed = await h.post(
        f"/v1/covenants/vouchers/{voucher['voucher_id']}/redeem",
        {"seller_pubkey": SELLER.hex, "amount_sompi": VOUCHER_AMOUNT, "holder_sig": "00" * 64},
    )
    assert redeemed.status_code == 200
    assert module.calls[-1][0] == "redemption"
    assert module.calls[-1][1]["hop"] == 1
    assert module.calls[-1][1]["holder_pubkey"] == HOLDER_B.pub


async def test_params_take_only_wellformed_contract_shas_from_app_covenants(
    h: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "app.covenants", _fake_covenants_module())
    h.app.dependency_overrides[get_covenants_api] = load_covenants
    body = (await h.get("/v1/covenants/params")).json()
    assert body["contracts"] == {"source": "app.covenants", "sha256": {"streaming_vault": "ab" * 32}}
    assert body["network"] == "kaspa:testnet-10"
    assert body["mainnet_enabled"] is False


@pytest.mark.parametrize("params", [None, "x", {"contract_shas": 5}, {"contract_shas": {"a": "short"}}])
async def test_params_survive_odd_or_failing_get_covenant_params(h: Harness, params: Any) -> None:
    api = CovenantsApi(
        source="app.covenants",
        verify_streaming_batch_voucher=COVENANTS.verify_streaming_batch_voucher,
        verify_equivocation_proof=COVENANTS.verify_equivocation_proof,
        verify_voucher_transfer=COVENANTS.verify_voucher_transfer,
        verify_voucher_redemption=COVENANTS.verify_voucher_redemption,
        get_covenant_params=lambda: params,
    )
    h.app.dependency_overrides[get_covenants_api] = lambda: api
    response = await h.get("/v1/covenants/params")
    assert response.status_code == 200
    assert response.json()["contracts"]["sha256"] == {}

    def raising() -> Any:
        raise RuntimeError("boom")

    h.app.dependency_overrides[get_covenants_api] = lambda: CovenantsApi(
        source="app.covenants",
        verify_streaming_batch_voucher=api.verify_streaming_batch_voucher,
        verify_equivocation_proof=api.verify_equivocation_proof,
        verify_voucher_transfer=api.verify_voucher_transfer,
        verify_voucher_redemption=api.verify_voucher_redemption,
        get_covenant_params=raising,
    )
    assert (await h.get("/v1/covenants/params")).status_code == 200


async def test_a_raising_or_non_bool_verifier_fails_closed(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(**_kw: Any) -> bool:
        raise RuntimeError("verifier bug")

    for value in (boom, lambda **_kw: 1, lambda **_kw: "yes", lambda **_kw: None):
        module = _fake_covenants_module(verify_streaming_batch_voucher=value)
        monkeypatch.setitem(sys.modules, "app.covenants", module)
        h.app.dependency_overrides[get_covenants_api] = load_covenants
        vault_id = (await h.stream(f"fc{id(value)}"))["vault_id"]
        response = await h.post(f"/v1/covenants/streaming/{vault_id}/batch", h.batch_body(f"fc{id(value)}", 1, 1, 1))
        assert response.status_code == 401


def test_shim_digests_equal_the_spec_layout_for_boundary_values() -> None:
    c, e, p, q = b"\xaa" * 32, b"\xbb" * 32, b"\xcc" * 32, b"\xdd" * 32
    for n in (0, 1, 255, 256, 2**32, U64_MAX):
        assert cr.streaming_batch_digest(c, n, n, n) == ref_streaming(c, n, n, n)
        assert cr.voucher_transfer_digest(c, n, p, q) == ref_transfer(c, n, p, q)
        assert cr.voucher_redemption_digest(c, n, p, q, n) == ref_redeem(c, n, p, q, n)
    assert cr.equivocation_digest(c, e, p) == ref_equivocation(c, e, p)
    digests = {
        cr.streaming_batch_digest(c, 1, 1, 1),
        cr.equivocation_digest(c, e, p),
        cr.voucher_transfer_digest(c, 1, p, q),
        cr.voucher_redemption_digest(c, 1, p, q, 1),
        registration_digest_streaming(c, p, q, 1),
        registration_digest_staking(c, p, "a", 1, 1),
        registration_digest_voucher(c, p, q, 1, 1),
    }
    assert len(digests) == 7
