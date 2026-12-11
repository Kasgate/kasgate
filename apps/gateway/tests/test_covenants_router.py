"""Gateway covenant API (KCOS-17, testnet-10) on top of 02's app.covenants (PR #98): no shim, real contract rules.

Every batch voucher, equivocation payload, delegation and redemption is signed with app.covenants' own signing helpers,
so the router is exercised against exactly the digests the pinned SilverScript contracts recompute on-chain.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import fakeredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from redis.exceptions import ConnectionError as RedisConnectionError

import app.covenants as covenants_module
from app import covenants as cov
from app import covenants_router as cr
from app.bip340 import public_key_from_secret, sign_schnorr
from app.covenants.staking import sign_epoch_payload
from app.covenants.voucher import sign_voucher_redemption, sign_voucher_transfer
from app.covenants_router import (
    MIN_VOUCHER_SOMPI,
    STAKING_INDEX_ACTIVE,
    STAKING_INDEX_ALL,
    STAKING_INDEX_SLASHABLE,
    claims,
    covenant_error_response,
    get_covenants_network,
    get_covenants_treasury,
    get_covenants_utxo_index,
    is_xonly_point,
    registration_digest_staking,
    registration_digest_streaming,
    registration_digest_voucher,
    release_if_equal,
)
from app.deps import get_redis
from app.main import create_app
from tests.conftest import OTHER_ADDRESS, TREASURY, SettingsOverride

NET = "kaspa:testnet-10"
CAPACITY = 1_000_000_000
STAKE = cov.MIN_STAKE_FUNDING_SOMPI
VOUCHER_AMOUNT = 100_000_000


# ---------------------------------------------------------------- keys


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


BUYER, SELLER, NODE, ISSUER, HOLDER, SUB_AGENT, SUB_AGENT_2, OTHER = (make_key(b) for b in range(0x21, 0x29))


def cid(label: str) -> bytes:
    return hashlib.sha256(f"covenant:{label}".encode()).digest()


def txid(label: str) -> str:
    return hashlib.sha256(f"tx:{label}".encode()).hexdigest()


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
class FakeLookup:
    """Stands in for the gateway's own node UTXO index (`KaspaEngine.utxos_for_address`): unspent outputs only."""

    outputs: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        self.calls.append(address)
        if self.error is not None:
            raise self.error
        return list(self.outputs.values())

    def fund(
        self, label: str, spk_hex: str, amount: int, index: int = 0, covenant_id: str | None = "label"
    ) -> tuple[str, int]:
        covenant = cid(label).hex() if covenant_id == "label" else covenant_id
        self.outputs[(txid(label), index)] = {
            "outpoint": {"transactionId": txid(label), "index": index},
            "utxoEntry": {
                "amount": amount,
                "scriptPublicKey": spk_hex,
                "blockDaaScore": 1_000,
                "covenantId": covenant,
            },
        }
        return txid(label), index

    def spend(self, tx_id: str, index: int = 0) -> None:
        del self.outputs[(tx_id, index)]


def staking_spk(node: Key = NODE) -> str:
    return cov.staking_vault_script_public_key(node.pub, TREASURY).hex()


@dataclass
class Harness:
    app: FastAPI
    client: httpx.AsyncClient
    redis: Any
    lookup: FakeLookup

    async def post(self, path: str, body: Any) -> httpx.Response:
        return await self.client.post(path, content=json.dumps(body), headers={"content-type": "application/json"})

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(path)

    # streaming
    def stream_body(self, label: str = "s", *, capacity: int = CAPACITY, **over: Any) -> dict[str, Any]:
        digest = registration_digest_streaming(cid(label), BUYER.pub, SELLER.pub, capacity)
        body = {
            "buyer_pubkey": BUYER.hex,
            "seller_pubkey": SELLER.hex,
            "covenant_id": cid(label).hex(),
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
        signature = cov.sign_streaming_batch_voucher(
            key.secret, network=NET, covenant_id=cid(label), sequence=sequence, batch_calls=calls, settled_sompi=settled
        )
        body = {"sequence": sequence, "batch_calls": calls, "settled_sompi": settled, "voucher_sig": signature.hex()}
        body.update(over)
        return body

    async def batch(self, vault_id: str, label: str, sequence: int, calls: int, settled: int) -> httpx.Response:
        return await self.post(
            f"/v1/covenants/streaming/{vault_id}/batch", self.batch_body(label, sequence, calls, settled)
        )

    # staking
    def stake_body(
        self,
        label: str = "k",
        *,
        slug: str | None = None,
        stake: int = STAKE,
        node: Key = NODE,
        funded: bool = True,
        **over: Any,
    ) -> dict[str, Any]:
        slug = slug or f"node-{label}"
        body: dict[str, Any] = {
            "node_pubkey": node.hex,
            "node_slug": slug,
            "covenant_id": cid(label).hex(),
            "stake_sompi": stake,
            "node_sig": node.sign(registration_digest_staking(cid(label), node.pub, slug, stake)),
        }
        if funded:
            tx, index = self.lookup.fund(label, staking_spk(node), stake)
            body.update(funding_txid=tx, funding_index=index)
        body.update(over)
        return body

    async def stake(self, label: str = "k", **over: Any) -> dict[str, Any]:
        response = await self.post("/v1/covenants/staking/register", self.stake_body(label, **over))
        assert response.status_code == 201, response.text
        return dict(response.json())

    def slash_body(
        self, label: str, epoch: bytes, a: bytes, b: bytes, key_a: Key = NODE, key_b: Key = NODE
    ) -> dict[str, Any]:
        def sig(key: Key, payload: bytes) -> str:
            return sign_epoch_payload(
                key.secret, network=NET, covenant_id=cid(label), epoch_hash=epoch, payload=payload
            ).hex()

        return {
            "epoch_hash": epoch.hex(),
            "payload_a": a.hex(),
            "payload_b": b.hex(),
            "sig_a": sig(key_a, a),
            "sig_b": sig(key_b, b),
        }

    # vouchers
    def issue_body(
        self, label: str = "v", *, amount: int = VOUCHER_AMOUNT, holder: Key = HOLDER, seller: Key = SELLER, **over: Any
    ) -> dict[str, Any]:
        digest = registration_digest_voucher(cid(label), ISSUER.pub, holder.pub, seller.pub, amount)
        body = {
            "issuer_pubkey": ISSUER.hex,
            "holder_pubkey": holder.hex,
            "seller_pubkey": seller.hex,
            "covenant_id": cid(label).hex(),
            "amount_sompi": amount,
            "issuer_sig": ISSUER.sign(digest),
        }
        body.update(over)
        return body

    async def issue(self, label: str = "v", **over: Any) -> dict[str, Any]:
        response = await self.post("/v1/covenants/vouchers/issue", self.issue_body(label, **over))
        assert response.status_code == 201, response.text
        return dict(response.json())

    def transfer_body(
        self, label: str, sub: Key = SUB_AGENT, cap: int = VOUCHER_AMOUNT, signer: Key = HOLDER, holder: Key = HOLDER
    ) -> dict[str, Any]:
        signature = sign_voucher_transfer(
            signer.secret,
            network=NET,
            covenant_id=cid(label),
            holder_pubkey=holder.pub,
            sub_agent_pubkey=sub.pub,
            cap_sompi=cap,
        )
        return {"sub_agent_pubkey": sub.hex, "cap_sompi": cap, "holder_sig": signature.hex()}

    def redeem_body(
        self, label: str, redeemer: Key, amount: int = VOUCHER_AMOUNT, sequence: int = 1, signer: Key | None = None
    ) -> dict[str, Any]:
        signature = sign_voucher_redemption(
            (signer or redeemer).secret,
            network=NET,
            covenant_id=cid(label),
            redeemer_pubkey=redeemer.pub,
            sequence=sequence,
            amount_sompi=amount,
        )
        return {
            "redeemer_pubkey": redeemer.hex,
            "sequence": sequence,
            "amount_sompi": amount,
            "redeemer_sig": signature.hex(),
        }

    async def transfer(self, voucher_id: str, body: dict[str, Any]) -> httpx.Response:
        return await self.post(f"/v1/covenants/vouchers/{voucher_id}/transfer", body)

    async def redeem(self, voucher_id: str, body: dict[str, Any]) -> httpx.Response:
        return await self.post(f"/v1/covenants/vouchers/{voucher_id}/redeem", body)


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
    lookup = FakeLookup()
    application.dependency_overrides[get_covenants_utxo_index] = lambda: lookup
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://gateway.test"
    ) as client:
        yield Harness(application, client, cov_redis, lookup)
    application.dependency_overrides.clear()


def assert_no_store(response: httpx.Response) -> None:
    assert response.headers["cache-control"] == "no-store"


def error_of(response: httpx.Response) -> str:
    assert_no_store(response)
    return str(response.json()["error"])


async def assert_all_keys_expire(redis: Any) -> None:
    keys = await redis.keys("*")
    assert keys
    for key in keys:
        assert await redis.ttl(key) > 0, key


# ---------------------------------------------------------------- direct app.covenants binding (no shim)


def test_router_binds_app_covenants_directly() -> None:
    assert cr.cov is covenants_module
    for gone in ("load_covenants", "CovenantsApi", "get_covenants_api", "COVENANTS_SOURCE", "shim_get_covenant_params"):
        assert not hasattr(cr, gone), gone
    assert MIN_VOUCHER_SOMPI == 40_000_000
    cov.settlement_figures(MIN_VOUCHER_SOMPI, MIN_VOUCHER_SOMPI)
    with pytest.raises(cov.CovenantError) as exc:
        cov.settlement_figures(MIN_VOUCHER_SOMPI - 1, MIN_VOUCHER_SOMPI - 1)
    assert exc.value.code == "below_min_out"


@pytest.mark.parametrize(
    ("code", "status", "error"),
    [
        ("bad_signature", 401, "invalid_signature"),
        ("wrong_network", 403, "covenants_testnet_only"),
        ("stale_sequence", 409, "stale_sequence"),
        ("settled_decreased", 409, "settled_decreased"),
        ("amount_decreased", 409, "amount_decreased"),
        ("redeemer_mismatch", 422, "redeemer_mismatch"),
        ("below_min_out", 422, "below_min_out"),
        ("out_of_range", 422, "out_of_range"),
        ("zero_covenant_id", 422, "zero_covenant_id"),
    ],
)
def test_covenant_error_mapping(code: str, status: int, error: str) -> None:
    mapped = covenant_error_response(cov.CovenantError(code, "x"))
    assert (mapped.status_code, mapped.code) == (status, error)


async def test_unexpected_verifier_errors_are_500_not_401(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    vault = await h.stream("boom")

    def boom(**_kwargs: Any) -> Any:
        raise RuntimeError("verifier bug")

    monkeypatch.setattr(covenants_module, "verify_streaming_batch_voucher", boom)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app, raise_app_exceptions=False), base_url="http://gateway.test"
    ) as client:
        response = await client.post(
            f"/v1/covenants/streaming/{vault['vault_id']}/batch", json=h.batch_body("boom", 1, 1, 50_000_000)
        )
    assert response.status_code == 500
    assert await h.redis.keys(cr.LOCK_PREFIX + "*") == []


async def test_verifiers_receive_tn10_network(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    real = cov.verify_streaming_batch_voucher

    def spy(**kwargs: Any) -> Any:
        seen.append(kwargs["network"])
        return real(**kwargs)

    monkeypatch.setattr(covenants_module, "verify_streaming_batch_voucher", spy)
    vault = await h.stream("net")
    assert (await h.batch(vault["vault_id"], "net", 1, 1, 50_000_000)).status_code == 200
    assert seen == ["kaspa:testnet-10"]


# ---------------------------------------------------------------- params


async def test_params_match_app_covenants_and_pr97_shape(h: Harness) -> None:
    response = await h.get("/v1/covenants/params")
    assert response.status_code == 200
    assert_no_store(response)
    body = response.json()
    params = cov.get_covenant_params()
    assert (body["network"], body["asset"], body["mainnet_enabled"]) == ("kaspa:testnet-10", "KAS", False)
    assert body["fee_per_mille"] == 15
    assert body["min_out_sompi"] == cov.MIN_OUT == 20_000_000
    assert body["max_script_int"] == 2**63 - 1
    assert body["max_fee_base_sompi"] == 614_891_469_123_651_653
    assert body["compiler_version"] == cov.COMPILER_VERSION
    streaming = body["streaming"]
    assert streaming["domain_separator"] == "KasGate-Streaming-Vault-v1"
    assert streaming["timeout_age_daa"] == 864_000
    assert streaming["close_paths"] == ["coop_close", "batch_close", "refund"]
    staking = body["staking"]
    assert staking["domain_separator"] == "KasGate-Node-Stake-Equivocation-v1"
    assert staking["min_stake_sompi"] == 1_000_000_000
    assert staking["min_stake_funding_sompi"] == cov.MIN_STAKE_FUNDING_SOMPI == 1_002_000_000
    assert staking["unbond_age_daa"] == 36_000
    assert staking["unbond_paths"] == ["initiate_unbond", "complete_unbond"]
    assert staking["slash_paths"] == ["slash"]
    assert staking["slash_address"] == TREASURY
    assert staking["slash_spk"] == cov.tn10_slash_script_public_key(TREASURY).hex()
    vouchers = body["vouchers"]
    assert vouchers["asset"] == "KAS"
    assert vouchers["transfer_domain_separator"] == "KasGate-Compute-Voucher-Transfer-v1"
    assert vouchers["redemption_domain_separator"] == "KasGate-Compute-Voucher-v1"
    assert vouchers["expiry_age_daa"] == cov.EXPIRY_AGE_DAA == 864_000
    assert vouchers["min_amount_sompi"] == 40_000_000
    assert vouchers["delegation"] == "single"
    contracts = body["contracts"]
    assert contracts["streaming_vault"] == params.streaming_vault.model_dump(mode="json")
    assert contracts["node_staking_vault"]["source_sha256"] == params.node_staking_vault.source_sha256
    assert contracts["compute_voucher"]["source_sha256"] == params.compute_voucher.source_sha256
    assert {e["name"]: e["dispatch_tag"] for e in contracts["node_staking_vault"]["entrypoints"]} == {
        "complete_unbond": "2f89f52f",
        "initiate_unbond": "a7245ce3",
        "slash": "1f7136c5",
    }
    assert "rwa" not in json.dumps(body).lower()


# ---------------------------------------------------------------- TN10 guard, Redis, rate limits, TTLs

ZERO_ID = "0" * 32
ALL_ROUTES: list[tuple[str, str]] = [
    ("GET", "/v1/covenants/params"),
    ("POST", "/v1/covenants/streaming/register"),
    ("POST", f"/v1/covenants/streaming/cvs_{ZERO_ID}/batch"),
    ("GET", f"/v1/covenants/streaming/cvs_{ZERO_ID}"),
    ("POST", "/v1/covenants/staking/register"),
    ("POST", f"/v1/covenants/staking/cvk_{ZERO_ID}/slash-proof"),
    ("GET", "/v1/covenants/staking"),
    ("GET", f"/v1/covenants/staking/cvk_{ZERO_ID}"),
    ("POST", "/v1/covenants/vouchers/issue"),
    ("POST", f"/v1/covenants/vouchers/cvv_{ZERO_ID}/transfer"),
    ("POST", f"/v1/covenants/vouchers/cvv_{ZERO_ID}/redeem"),
    ("GET", f"/v1/covenants/vouchers/cvv_{ZERO_ID}"),
]


@pytest.mark.parametrize(("method", "path"), ALL_ROUTES)
@pytest.mark.parametrize("network", ["kaspa:mainnet", "kaspa:testnet-11"])
async def test_every_endpoint_refuses_non_tn10(h: Harness, method: str, path: str, network: str) -> None:
    h.app.dependency_overrides[get_covenants_network] = lambda: network
    response = await (h.post(path, h.stream_body()) if method == "POST" else h.get(path))
    assert response.status_code == 403
    assert error_of(response) == "covenants_testnet_only"
    assert await h.redis.dbsize() == 0


@pytest.mark.parametrize(("method", "path"), ALL_ROUTES)
@pytest.mark.parametrize("rate_limited", [True, False])
async def test_redis_down_is_503_redis_unavailable_everywhere(
    h: Harness, override_settings: SettingsOverride, method: str, path: str, rate_limited: bool
) -> None:
    if not rate_limited:
        override_settings(rate_limit_enabled="false")
    h.app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    bodies = {
        "streaming/register": h.stream_body(),
        "batch": h.batch_body("s", 1, 1, 50_000_000),
        "staking/register": h.stake_body(),
        "slash-proof": h.slash_body("k", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32),
        "issue": h.issue_body(),
        "transfer": h.transfer_body("v"),
        "redeem": h.redeem_body("v", HOLDER),
    }
    body = next((b for suffix, b in bodies.items() if path.endswith(suffix)), {})
    response = await (h.post(path, body) if method == "POST" else h.get(path))
    if path.endswith("/params"):  # static document: the rate limiter fails open
        assert response.status_code == 200, response.text
        assert_no_store(response)
        assert response.json()["network"] == "kaspa:testnet-10"
        return
    assert response.status_code == 503, response.text
    assert error_of(response) == "redis_unavailable"


@pytest.mark.parametrize("rate_limit_enabled", ["true", "false"])
async def test_params_is_served_when_redis_is_down(
    h: Harness, override_settings: SettingsOverride, rate_limit_enabled: str
) -> None:
    override_settings(rate_limit_enabled=rate_limit_enabled)
    h.app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    response = await h.get("/v1/covenants/params")
    assert response.status_code == 200
    assert_no_store(response)
    assert response.json()["contracts"]["compute_voucher"]["source_sha256"]


@pytest.mark.parametrize(
    "path", ["/v1/covenants/params", "/v1/covenants/staking", f"/v1/covenants/vouchers/cvv_{ZERO_ID}"]
)
async def test_gets_are_rate_limited(h: Harness, override_settings: SettingsOverride, path: str) -> None:
    override_settings(rl_unpaid_proxy_per_minute=2)
    codes = [(await h.get(path)).status_code for _ in range(3)]
    assert codes[2] == 429
    assert_no_store(await h.get(path))


async def test_writes_are_rate_limited(h: Harness, override_settings: SettingsOverride) -> None:
    override_settings(rl_unpaid_proxy_per_minute=2)
    codes = [(await h.post("/v1/covenants/streaming/register", {})).status_code for _ in range(3)]
    assert codes == [422, 422, 429]


async def test_every_written_key_has_a_bounded_ttl(h: Harness) -> None:
    vault = await h.stream("ttl")
    assert (await h.batch(vault["vault_id"], "ttl", 1, 1, 50_000_000)).status_code == 200
    staked = await h.stake("ttl-verified")
    await h.stake("ttl-unverified", funded=False)
    slash = h.slash_body("ttl-verified", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    assert (await h.post(f"/v1/covenants/staking/{staked['vault_id']}/slash-proof", slash)).status_code == 200
    voucher = await h.issue("ttl")
    assert (await h.transfer(voucher["voucher_id"], h.transfer_body("ttl"))).status_code == 200
    assert (await h.redeem(voucher["voucher_id"], h.redeem_body("ttl", SUB_AGENT))).status_code == 200
    await assert_all_keys_expire(h.redis)
    assert await h.redis.ttl(cr.STAKING_PREFIX + staked["vault_id"]) > cr.UNVERIFIED_TTL_SECONDS
    for key in await h.redis.keys(cr.STAKING_PREFIX + "*"):
        if not key.endswith(staked["vault_id"]):
            assert await h.redis.ttl(key) <= cr.UNVERIFIED_TTL_SECONDS


async def test_updates_never_extend_a_records_life(h: Harness) -> None:
    vault = await h.stream("life")
    key = cr.STREAMING_PREFIX + vault["vault_id"]
    await h.redis.expire(key, 1000)
    assert (await h.batch(vault["vault_id"], "life", 1, 1, 50_000_000)).status_code == 200
    assert await h.redis.ttl(key) <= cr.RECORD_TTL_SECONDS
    assert (await h.get(f"/v1/covenants/streaming/{vault['vault_id']}")).json()["expires_at"] == vault["expires_at"]


async def test_corrupt_record_is_503(h: Harness) -> None:
    await h.redis.set(cr.STREAMING_PREFIX + "cvs_" + "a" * 32, "{not json", ex=60)
    response = await h.get("/v1/covenants/streaming/cvs_" + "a" * 32)
    assert (response.status_code, error_of(response)) == (503, "state_unavailable")


@pytest.mark.parametrize(
    "path",
    [
        "/v1/covenants/streaming/nope",
        "/v1/covenants/streaming/cvs_" + "A" * 32,
        "/v1/covenants/staking/cvs_" + "0" * 32,
        "/v1/covenants/vouchers/cvv_" + "0" * 31,
    ],
)
async def test_malformed_ids_are_404(h: Harness, path: str) -> None:
    response = await h.get(path)
    assert response.status_code == 404
    assert_no_store(response)


# ---------------------------------------------------------------- request hardening


async def test_oversized_body_is_413(h: Harness) -> None:
    big = json.dumps({"pad": "x" * (cr.MAX_BODY_BYTES + 10)})
    response = await h.client.post("/v1/covenants/streaming/register", content=big)
    assert (response.status_code, error_of(response)) == (413, "payload_too_large")

    async def chunks() -> AsyncIterator[bytes]:
        for _ in range(cr.MAX_BODY_BYTES // 1024 + 2):
            yield b" " * 1024

    assert (await h.client.post("/v1/covenants/vouchers/issue", content=chunks())).status_code == 413


@pytest.mark.parametrize(
    "raw", [b"[" * 10_000, b'{"a":' * 3_000, b"{not json", b"\xff\xfe", b'{"capacity_sompi": NaN}', b""]
)
async def test_invalid_or_deeply_nested_json_is_400(h: Harness, raw: bytes) -> None:
    response = await h.client.post("/v1/covenants/streaming/register", content=raw)
    assert (response.status_code, error_of(response)) == (400, "invalid_json")


async def test_recursion_error_is_400(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RecursionError

    monkeypatch.setattr(cr.json, "loads", boom)
    assert (await h.post("/v1/covenants/vouchers/issue", {})).status_code == 400


@pytest.mark.parametrize("payload", [[], "x", 5, None])
async def test_non_object_body_is_422(h: Harness, payload: Any) -> None:
    assert (await h.post("/v1/covenants/streaming/register", payload)).status_code == 422


async def test_extra_fields_are_rejected(h: Harness) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(extra_field=1))
    assert response.status_code == 422
    assert "extra_field" in response.json()["message"]


@pytest.mark.parametrize("bad", ["", "zz", "ab" * 31, "ab" * 33, "0x" + "ab" * 32, 5, None])
@pytest.mark.parametrize("name", ["buyer_pubkey", "covenant_id", "buyer_sig"])
async def test_hex_fields_have_exact_lengths(h: Harness, name: str, bad: Any) -> None:
    assert (await h.post("/v1/covenants/streaming/register", h.stream_body(**{name: bad}))).status_code == 422


async def test_pubkey_must_be_a_curve_point(h: Harness) -> None:
    off_curve = next(x for x in range(1, 200) if not is_xonly_point(x))
    response = await h.post(
        "/v1/covenants/streaming/register", h.stream_body(seller_pubkey=off_curve.to_bytes(32, "big").hex())
    )
    assert response.status_code == 422
    assert not is_xonly_point(0)


async def test_uppercase_hex_is_normalised(h: Harness) -> None:
    body = h.stream_body()
    body["covenant_id"] = body["covenant_id"].upper()
    body["buyer_sig"] = body["buyer_sig"].upper()
    response = await h.post("/v1/covenants/streaming/register", body)
    assert response.status_code == 201
    assert response.json()["covenant_id"] == cid("s").hex()


# ---------------------------------------------------------------- streaming vaults


async def test_streaming_register_derives_vault_script(h: Harness) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body())
    assert response.status_code == 201
    assert_no_store(response)
    vault = response.json()
    assert vault["vault_id"].startswith("cvs_")
    assert (vault["status"], vault["network"], vault["asset"]) == ("active", "kaspa:testnet-10", "KAS")
    assert vault["script_public_key"] == cov.streaming_vault_script_public_key(BUYER.pub, SELLER.pub, TREASURY).hex()
    assert vault["vault_address"] == cov.streaming_vault_address(BUYER.pub, SELLER.pub, TREASURY)
    assert vault["vault_address"].startswith("kaspatest:")
    assert vault["timeout_age_daa"] == cov.STREAMING_TIMEOUT_AGE_DAA
    assert (vault["last_sequence"], vault["last_batch_calls"], vault["last_settled_sompi"]) == (0, 0, 0)
    assert (await h.get(f"/v1/covenants/streaming/{vault['vault_id']}")).json() == vault


@pytest.mark.parametrize(
    ("over", "status", "error"),
    [
        ({"covenant_id": "00" * 32}, 422, "zero_covenant_id"),
        ({"capacity_sompi": 499_999_999}, 422, "capacity_too_low"),
        ({"capacity_sompi": cov.MAX_FEE_BASE_SOMPI + 1}, 422, "invalid_request"),
        ({"capacity_sompi": 2**63}, 422, "invalid_request"),
        ({"capacity_sompi": 0}, 422, "invalid_request"),
        ({"seller_pubkey": BUYER.hex}, 422, "same_party"),
        ({"buyer_sig": OTHER.sign(b"\x00" * 32)}, 401, "invalid_signature"),
        ({"capacity_sompi": CAPACITY + 1}, 401, "invalid_signature"),
    ],
)
async def test_streaming_register_rejections(h: Harness, over: dict[str, Any], status: int, error: str) -> None:
    response = await h.post("/v1/covenants/streaming/register", h.stream_body(**over))
    assert (response.status_code, error_of(response)) == (status, error)
    assert await h.redis.keys(cr.STREAMING_PREFIX + "*") == []


async def test_streaming_capacity_at_max_fee_base_is_accepted(h: Harness) -> None:
    await h.stream("max", capacity=cov.MAX_FEE_BASE_SOMPI)


async def test_streaming_duplicate_covenant_id_is_409_including_a_race(h: Harness) -> None:
    await h.stream("dup")
    again = await h.post("/v1/covenants/streaming/register", h.stream_body("dup"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    results = await asyncio.gather(
        *(h.post("/v1/covenants/streaming/register", h.stream_body("race")) for _ in range(4))
    )
    assert sorted(r.status_code for r in results) == [201, 409, 409, 409]


async def test_streaming_batch_happy_path_returns_close_figures(h: Harness) -> None:
    vault = await h.stream("b")
    response = await h.batch(vault["vault_id"], "b", 1, 2, 50_000_000)
    assert response.status_code == 200
    assert_no_store(response)
    state = response.json()
    assert (state["last_sequence"], state["last_batch_calls"], state["last_settled_sompi"]) == (1, 2, 50_000_000)
    figures = cov.settlement_figures(50_000_000, CAPACITY)
    assert state["close_figures"] == {
        "amount_sompi": 50_000_000,
        "fee_sompi": figures.fee_sompi,
        "seller_out_sompi": figures.seller_out_sompi,
        "treasury_out_sompi": figures.treasury_out_sompi,
        "change_min_sompi": figures.change_min_sompi,
    }
    assert (await h.batch(vault["vault_id"], "b", 7, 2, 50_000_000)).status_code == 200
    final = await h.batch(vault["vault_id"], "b", 8, 9, CAPACITY)
    assert final.status_code == 200
    assert final.json()["close_figures"]["change_min_sompi"] is None
    assert (await h.get(f"/v1/covenants/streaming/{vault['vault_id']}")).json() == final.json()


@pytest.mark.parametrize(
    ("batch", "status", "error"),
    [
        ((1, 1, 0), 422, "invalid_request"),
        ((1, 1, 39_999_999), 422, "below_min_out"),
        ((1, 1, CAPACITY + 1), 422, "over_capacity"),
        ((1, 1, cov.MAX_FEE_BASE_SOMPI + 1), 422, "invalid_request"),
        ((2**63, 1, 50_000_000), 422, "invalid_request"),
        ((1, 2**63, 50_000_000), 422, "invalid_request"),
        ((0, 1, 50_000_000), 422, "invalid_request"),
        ((1, 0, 50_000_000), 422, "invalid_request"),
    ],
)
async def test_streaming_batch_bounds_come_from_app_covenants(
    h: Harness, batch: tuple[int, int, int], status: int, error: str
) -> None:
    vault_id = (await h.stream("bounds"))["vault_id"]
    seq, calls, settled = batch
    body = {"sequence": seq, "batch_calls": calls, "settled_sompi": settled, "voucher_sig": "00" * 64}
    if 1 <= settled <= cov.MAX_FEE_BASE_SOMPI and 1 <= seq < 2**63 and 1 <= calls < 2**63:
        body = h.batch_body("bounds", seq, calls, settled)
    response = await h.post(f"/v1/covenants/streaming/{vault_id}/batch", body)
    assert (response.status_code, error_of(response)) == (status, error)


async def test_streaming_batch_accepts_exact_min_out_floor(h: Harness) -> None:
    vault_id = (await h.stream("floor"))["vault_id"]
    assert (await h.batch(vault_id, "floor", 1, 1, 40_000_000)).status_code == 200


@pytest.mark.parametrize(
    ("second", "error"),
    [
        ((4, 6, 60_000_000), "stale_sequence"),
        ((5, 6, 60_000_000), "stale_sequence"),
        ((6, 6, 49_999_999), "settled_decreased"),
        ((6, 4, 60_000_000), "batch_calls_decreased"),
    ],
)
async def test_streaming_batch_monotonicity_is_409(h: Harness, second: tuple[int, int, int], error: str) -> None:
    vault_id = (await h.stream("m"))["vault_id"]
    assert (await h.batch(vault_id, "m", 5, 5, 50_000_000)).status_code == 200
    response = await h.batch(vault_id, "m", *second)
    assert (response.status_code, error_of(response)) == (409, error)
    state = (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()
    assert (state["last_sequence"], state["last_settled_sompi"]) == (5, 50_000_000)


async def test_streaming_batch_rejects_bad_signatures(h: Harness) -> None:
    vault_id = (await h.stream("sig"))["vault_id"]
    path = f"/v1/covenants/streaming/{vault_id}/batch"
    for body in [
        h.batch_body("sig", 1, 1, 50_000_000, key=SELLER),
        h.batch_body("sig", 1, 1, 50_000_000, key=OTHER),
        h.batch_body("sig", 1, 1, 50_000_000, settled_sompi=50_000_001),
        h.batch_body("sig", 1, 1, 50_000_000, sequence=2),
        h.batch_body("other-cov", 1, 1, 50_000_000),
        h.batch_body("sig", 1, 1, 50_000_000, voucher_sig="00" * 64),
    ]:
        response = await h.post(path, body)
        assert (response.status_code, error_of(response)) == (401, "invalid_signature")
    assert (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()["last_sequence"] == 0


async def test_streaming_batch_unknown_vault_is_404(h: Harness) -> None:
    response = await h.post("/v1/covenants/streaming/cvs_" + "1" * 32 + "/batch", h.batch_body("x", 1, 1, 50_000_000))
    assert (response.status_code, error_of(response)) == (404, "vault_not_found")


async def test_streaming_concurrent_same_sequence_has_one_winner(h: Harness) -> None:
    vault_id = (await h.stream("race"))["vault_id"]
    results = await asyncio.gather(*(h.batch(vault_id, "race", 1, 1, 50_000_000 + i) for i in range(5)))
    assert [r.status_code for r in results].count(200) == 1
    assert all(r.status_code in {200, 409} for r in results)
    busy = [r for r in results if r.status_code == 409 and r.json()["error"] == "busy"]
    assert all(r.headers["retry-after"] == "1" for r in busy)
    assert (await h.get(f"/v1/covenants/streaming/{vault_id}")).json()["last_sequence"] == 1
    assert await h.redis.keys(cr.LOCK_PREFIX + "*") == []


# ---------------------------------------------------------------- staking vaults


async def test_staking_register_verified_pins_params_and_is_listed(h: Harness) -> None:
    response = await h.post("/v1/covenants/staking/register", h.stake_body())
    assert response.status_code == 201
    assert_no_store(response)
    vault = response.json()
    assert vault["status"] == "active"
    assert vault["funding_verified"] is True
    assert vault["unbond_age_daa"] == cov.UNBOND_AGE_DAA
    assert vault["min_stake_sompi"] == cov.MIN_STAKE_SOMPI
    assert vault["slash_address"] == TREASURY
    assert vault["slash_spk"] == cov.tn10_slash_script_public_key(TREASURY).hex()
    assert vault["script_public_key"] == staking_spk()
    assert vault["vault_address"] == cov.staking_vault_address(NODE.pub, TREASURY)
    assert h.lookup.calls == [cov.staking_vault_address(NODE.pub, TREASURY)]
    listed = (await h.get("/v1/covenants/staking")).json()
    assert [v["vault_id"] for v in listed["vaults"]] == [vault["vault_id"]]
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json() == vault


async def test_unverified_stake_is_registered_but_never_listed(h: Harness) -> None:
    vault = await h.stake("unfunded", funded=False)
    assert vault["funding_verified"] is False
    assert vault["funding_txid"] is None
    for query in ("", "?status=active", "?status=slashable"):
        listed = (await h.get("/v1/covenants/staking" + query)).json()
        assert listed["vaults"] == []
        assert listed["total"] == 0
    assert await h.redis.ttl(cr.STAKING_PREFIX + vault["vault_id"]) <= cr.UNVERIFIED_TTL_SECONDS
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).status_code == 200


@pytest.mark.parametrize(
    ("over", "status", "error"),
    [
        ({"stake": cov.MIN_STAKE_SOMPI}, 422, "stake_too_low"),
        ({"stake": cov.MIN_STAKE_FUNDING_SOMPI - 1}, 422, "stake_too_low"),
        ({"stake": 2**63}, 422, "invalid_request"),
        ({"covenant_id": "00" * 32}, 422, "zero_covenant_id"),
        ({"unbond_age_daa": 36_000}, 422, "invalid_request"),
        ({"slug": "UPPER"}, 422, "invalid_request"),
        ({"slug": "-lead"}, 422, "invalid_request"),
        ({"node_sig": OTHER.sign(b"\x01" * 32)}, 401, "invalid_signature"),
        ({"funding_index": None}, 422, "invalid_request"),
    ],
)
async def test_staking_register_rejections(h: Harness, over: dict[str, Any], status: int, error: str) -> None:
    kwargs = {k: over.pop(k) for k in ("stake", "slug") if k in over}
    body = h.stake_body("rej", **kwargs)
    body.update(over)
    body = {k: v for k, v in body.items() if v is not None}
    response = await h.post("/v1/covenants/staking/register", body)
    assert (response.status_code, error_of(response)) == (status, error)
    assert await h.redis.keys(cr.CLAIM_PREFIX + "*") == []


async def test_registration_signature_binds_pinned_unbond_age(h: Harness) -> None:
    body = h.stake_body("bind")
    body["stake_sompi"] = STAKE + 1
    assert (await h.post("/v1/covenants/staking/register", body)).status_code == 401


@pytest.mark.parametrize(
    ("setup", "status", "error"),
    [
        ("missing", 422, "funding_not_found"),
        ("wrong_spk", 422, "funding_spk_mismatch"),
        ("wrong_amount", 422, "funding_amount_mismatch"),
        ("lookup_error", 503, "funding_lookup_unavailable"),
        ("no_lookup", 503, "funding_lookup_unavailable"),
    ],
)
async def test_staking_funding_verification_failures(h: Harness, setup: str, status: int, error: str) -> None:
    body = h.stake_body("fund")
    key = (body["funding_txid"], body["funding_index"])
    if setup == "missing":
        del h.lookup.outputs[key]
    elif setup == "wrong_spk":
        h.lookup.fund("fund", staking_spk(OTHER), STAKE)
    elif setup == "wrong_amount":
        h.lookup.fund("fund", staking_spk(), STAKE - 1)
    elif setup == "lookup_error":
        h.lookup.error = httpx.ConnectError("down")
    else:
        h.app.dependency_overrides[get_covenants_utxo_index] = lambda: None
    response = await h.post("/v1/covenants/staking/register", body)
    assert (response.status_code, error_of(response)) == (status, error)
    assert await h.redis.dbsize() <= 1  # only the rate-limit counter, never a record or claim


async def test_node_slug_and_funding_outpoint_are_unique(h: Harness) -> None:
    await h.stake("first", slug="relay-one")
    taken = await h.post("/v1/covenants/staking/register", h.stake_body("second", slug="relay-one"))
    assert (taken.status_code, error_of(taken)) == (409, "node_slug_taken")
    # The failed registration released its covenant-id claim, so that covenant can still register.
    assert (await h.post("/v1/covenants/staking/register", h.stake_body("second", slug="relay-two"))).status_code == 201
    reused = h.stake_body("third", slug="relay-three")
    reused["funding_txid"], reused["funding_index"] = txid("first"), 0
    reused_resp = await h.post("/v1/covenants/staking/register", reused)
    assert reused_resp.status_code in {409, 422}
    races = await asyncio.gather(
        *(h.post("/v1/covenants/staking/register", h.stake_body(f"r{i}", slug="contested")) for i in range(4))
    )
    assert sorted(r.status_code for r in races) == [201, 409, 409, 409]


async def test_funding_outpoint_reuse_is_rejected(h: Harness) -> None:
    await h.stake("orig", slug="orig")
    body = h.stake_body("copy", slug="copy", funded=False)
    body["funding_txid"], body["funding_index"] = txid("orig"), 0
    # Same node and stake, so SPK and amount match; the outpoint's on-chain covenant id ("orig") does not.
    response = await h.post("/v1/covenants/staking/register", body)
    assert (response.status_code, error_of(response)) == (422, "funding_covenant_mismatch")
    again = await h.post("/v1/covenants/staking/register", h.stake_body("orig", slug="orig-two"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    assert await h.redis.zcard(STAKING_INDEX_ALL) == 1


async def test_staking_duplicate_covenant_id_is_409(h: Harness) -> None:
    await h.stake("dup", slug="a1")
    again = await h.post("/v1/covenants/staking/register", h.stake_body("dup", slug="a2"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    assert await h.redis.zcard(STAKING_INDEX_ALL) == 1


async def test_claims_are_released_on_any_exception(h: Harness) -> None:
    with pytest.raises(asyncio.CancelledError):
        async with claims(h.redis, "owner", 60) as held:
            await held.claim("x", "taken", "taken")
            assert await h.redis.get(cr.CLAIM_PREFIX + "x") == "owner"
            raise asyncio.CancelledError
    assert await h.redis.get(cr.CLAIM_PREFIX + "x") is None


async def test_slash_proof_with_real_equivocation(h: Harness) -> None:
    vault = await h.stake("slash")
    body = h.slash_body("slash", b"\x10" * 32, b"\x11" * 32, b"\x12" * 32)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", body)
    assert response.status_code == 200
    assert_no_store(response)
    state = response.json()
    assert state["status"] == "slashable"
    proof = state["fraud_proof"]
    assert proof["digest_a"] == cov.equivocation_digest(NET, cid("slash"), b"\x10" * 32, b"\x11" * 32).hex()
    assert proof["min_slash_output_sompi"] == cov.slash_min_output(stake_sompi=STAKE)
    assert await h.redis.zscore(STAKING_INDEX_ACTIVE, vault["vault_id"]) is None
    assert await h.redis.zscore(STAKING_INDEX_SLASHABLE, vault["vault_id"]) is not None
    slashable = (await h.get("/v1/covenants/staking?status=slashable")).json()
    assert [v["vault_id"] for v in slashable["vaults"]] == [vault["vault_id"]]
    assert (await h.get("/v1/covenants/staking?status=active")).json()["vaults"] == []


async def test_slash_proof_rejections(h: Harness) -> None:
    vault = await h.stake("sr")
    path = f"/v1/covenants/staking/{vault['vault_id']}/slash-proof"
    epoch, a, b = b"\x01" * 32, b"\x02" * 32, b"\x03" * 32
    good = h.slash_body("sr", epoch, a, b)
    same = await h.post(path, h.slash_body("sr", epoch, a, a))
    assert (same.status_code, error_of(same)) == (422, "same_payload")
    for body in [
        h.slash_body("sr", epoch, a, b, key_a=OTHER),
        h.slash_body("sr", epoch, a, b, key_b=OTHER),
        {**good, "sig_a": good["sig_b"], "sig_b": good["sig_a"]},
        {**good, "sig_b": h.slash_body("sr", b"\x09" * 32, a, b)["sig_b"]},
        {**good, **{k: h.slash_body("elsewhere", epoch, a, b)[k] for k in ("sig_a", "sig_b")}},
    ]:
        response = await h.post(path, body)
        assert (response.status_code, error_of(response)) == (401, "invalid_signature")
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()["status"] == "active"
    assert (await h.post(path, good)).status_code == 200
    again = await h.post(path, h.slash_body("sr", b"\x07" * 32, a, b))
    assert (again.status_code, error_of(again)) == (409, "already_slashable")
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()["fraud_proof"][
        "epoch_hash"
    ] == epoch.hex()


async def test_slash_proof_requires_the_canonical_slash_spk(h: Harness) -> None:
    vault = await h.stake("canon")
    h.app.dependency_overrides[get_covenants_treasury] = lambda: OTHER_ADDRESS
    response = await h.post(
        f"/v1/covenants/staking/{vault['vault_id']}/slash-proof",
        h.slash_body("canon", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32),
    )
    assert (response.status_code, error_of(response)) == (422, "invalid_slash_spk")


async def test_concurrent_slash_proofs_have_one_winner(h: Harness) -> None:
    vault = await h.stake("slashrace")
    path = f"/v1/covenants/staking/{vault['vault_id']}/slash-proof"
    bodies = [h.slash_body("slashrace", bytes([i]) * 32, b"\x02" * 32, b"\x03" * 32) for i in range(1, 5)]
    results = await asyncio.gather(*(h.post(path, b) for b in bodies))
    assert [r.status_code for r in results].count(200) == 1
    assert all(r.status_code in {200, 409} for r in results)


async def test_slash_unknown_vault_is_404(h: Harness) -> None:
    response = await h.post(
        "/v1/covenants/staking/cvk_" + "2" * 32 + "/slash-proof",
        h.slash_body("x", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32),
    )
    assert response.status_code == 404


async def test_staking_list_filters_paginates_and_prunes_expired(h: Harness) -> None:
    ids = [(await h.stake(f"list{i}"))["vault_id"] for i in range(5)]
    await h.stake("list-unfunded", funded=False)
    for i in (1, 3):
        slash = h.slash_body(f"list{i}", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
        assert (await h.post(f"/v1/covenants/staking/{ids[i]}/slash-proof", slash)).status_code == 200
    everything = (await h.get("/v1/covenants/staking")).json()
    assert (everything["total"], everything["limit"], everything["offset"]) == (5, 50, 0)
    assert {v["vault_id"] for v in everything["vaults"]} == set(ids)
    assert all(v["funding_verified"] for v in everything["vaults"])
    active = (await h.get("/v1/covenants/staking?status=active")).json()
    assert {v["vault_id"] for v in active["vaults"]} == {ids[0], ids[2], ids[4]}
    paged = []
    for offset in (0, 2, 4):
        paged += [
            v["vault_id"] for v in (await h.get(f"/v1/covenants/staking?limit=2&offset={offset}")).json()["vaults"]
        ]
    assert sorted(paged) == sorted(ids)
    await h.redis.zadd(STAKING_INDEX_ALL, {"cvk_" + "9" * 32: 1})  # an expired member
    assert (await h.get("/v1/covenants/staking")).json()["total"] == 5


async def test_staking_list_query_validation(h: Harness) -> None:
    for query in ("limit=0", "limit=201", "limit=abc", "offset=-1", "offset=100001", "status=bogus", "limit=%C2%B2"):
        response = await h.get("/v1/covenants/staking?" + query)
        assert response.status_code == 422, query
        assert_no_store(response)


# ---------------------------------------------------------------- compute credit vouchers


async def test_voucher_issue_binds_seller_and_pins_expiry(h: Harness) -> None:
    response = await h.post("/v1/covenants/vouchers/issue", h.issue_body())
    assert response.status_code == 201
    assert_no_store(response)
    voucher = response.json()
    assert voucher["voucher_id"].startswith("cvv_")
    assert (voucher["status"], voucher["delegation"], voucher["redemption"]) == ("active", None, None)
    assert voucher["seller_pubkey"] == SELLER.hex
    assert voucher["expiry_age_daa"] == cov.EXPIRY_AGE_DAA
    assert voucher["active_redeemer_pubkey"] == HOLDER.hex
    assert voucher["script_public_key"] == cov.voucher_script_public_key(HOLDER.pub, SELLER.pub, TREASURY).hex()
    assert voucher["voucher_address"] == cov.voucher_address(HOLDER.pub, SELLER.pub, TREASURY)
    assert (await h.get(f"/v1/covenants/vouchers/{voucher['voucher_id']}")).json() == voucher
    pinned = await h.post("/v1/covenants/vouchers/issue", h.issue_body("pinned", expiry_age_daa=cov.EXPIRY_AGE_DAA))
    assert pinned.status_code == 201


@pytest.mark.parametrize(
    ("kwargs", "over", "status", "error"),
    [
        ({"amount": 39_999_999}, {}, 422, "below_min_out"),
        ({"amount": cov.MAX_FEE_BASE_SOMPI + 1}, {}, 422, "invalid_request"),
        ({"amount": 2**63}, {}, 422, "invalid_request"),
        ({}, {"expiry_age_daa": 72_000}, 422, "expiry_age_mismatch"),
        ({}, {"covenant_id": "00" * 32}, 422, "zero_covenant_id"),
        ({"seller": HOLDER}, {}, 422, "same_party"),
        ({}, {"seller_pubkey": OTHER.hex}, 401, "invalid_signature"),
        ({}, {"holder_pubkey": OTHER.hex}, 401, "invalid_signature"),
        ({}, {"amount_sompi": VOUCHER_AMOUNT + 1}, 401, "invalid_signature"),
        ({}, {"issuer_sig": OTHER.sign(b"\x01" * 32)}, 401, "invalid_signature"),
    ],
)
async def test_voucher_issue_rejections(
    h: Harness, kwargs: dict[str, Any], over: dict[str, Any], status: int, error: str
) -> None:
    body = {**h.issue_body("rej", **kwargs), **over}
    response = await h.post("/v1/covenants/vouchers/issue", body)
    assert (response.status_code, error_of(response)) == (status, error)


async def test_voucher_issue_floor_and_duplicate(h: Harness) -> None:
    await h.issue("floor", amount=40_000_000)
    again = await h.post("/v1/covenants/vouchers/issue", h.issue_body("floor", amount=40_000_000))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")


async def test_holder_redeems_an_undelegated_voucher(h: Harness) -> None:
    voucher_id = (await h.issue("hold"))["voucher_id"]
    response = await h.redeem(voucher_id, h.redeem_body("hold", HOLDER, 60_000_000))
    assert response.status_code == 200
    state = response.json()
    assert state["status"] == "redeemed"
    redemption = state["redemption"]
    assert (redemption["redeemer_pubkey"], redemption["delegated"], redemption["amount_sompi"]) == (
        HOLDER.hex,
        False,
        60_000_000,
    )
    figures = cov.settlement_figures(60_000_000, VOUCHER_AMOUNT)
    assert redemption["figures"]["seller_out_sompi"] == figures.seller_out_sompi
    again = await h.redeem(voucher_id, h.redeem_body("hold", HOLDER, 60_000_000, sequence=2))
    assert (again.status_code, error_of(again)) == (409, "already_redeemed")
    late = await h.transfer(voucher_id, h.transfer_body("hold"))
    assert (late.status_code, error_of(late)) == (409, "already_redeemed")


async def test_single_delegation_and_sub_agent_redemption(h: Harness) -> None:
    voucher_id = (await h.issue("deleg"))["voucher_id"]
    response = await h.transfer(voucher_id, h.transfer_body("deleg", cap=80_000_000))
    assert response.status_code == 200
    state = response.json()
    assert state["delegation"]["sub_agent_pubkey"] == SUB_AGENT.hex
    assert state["delegation"]["cap_sompi"] == 80_000_000
    assert state["active_redeemer_pubkey"] == SUB_AGENT.hex
    second = await h.transfer(voucher_id, h.transfer_body("deleg", sub=SUB_AGENT_2))
    assert (second.status_code, error_of(second)) == (409, "already_delegated")
    holder_now = await h.redeem(voucher_id, h.redeem_body("deleg", HOLDER))
    assert (holder_now.status_code, error_of(holder_now)) == (422, "redeemer_mismatch")
    stranger = await h.redeem(voucher_id, h.redeem_body("deleg", SUB_AGENT_2, 50_000_000))
    assert (stranger.status_code, error_of(stranger)) == (422, "redeemer_mismatch")
    over_cap = await h.redeem(voucher_id, h.redeem_body("deleg", SUB_AGENT, 80_000_001))
    assert (over_cap.status_code, error_of(over_cap)) == (422, "over_cap")
    forged = await h.redeem(voucher_id, h.redeem_body("deleg", SUB_AGENT, 50_000_000, signer=OTHER))
    assert (forged.status_code, error_of(forged)) == (401, "invalid_signature")
    ok = await h.redeem(voucher_id, h.redeem_body("deleg", SUB_AGENT, 80_000_000))
    assert ok.status_code == 200
    assert ok.json()["redemption"]["delegated"] is True
    double = await h.redeem(voucher_id, h.redeem_body("deleg", SUB_AGENT, 80_000_000, sequence=2))
    assert (double.status_code, error_of(double)) == (409, "already_redeemed")


@pytest.mark.parametrize(
    ("body_kwargs", "status", "error"),
    [
        ({"sub": HOLDER}, 422, "self_transfer"),
        ({"cap": VOUCHER_AMOUNT + 1}, 422, "over_capacity"),
        ({"cap": 39_999_999}, 422, "below_min_out"),
        ({"signer": OTHER}, 401, "invalid_signature"),
        ({"signer": ISSUER}, 401, "invalid_signature"),
        ({"holder": OTHER, "signer": OTHER}, 401, "invalid_signature"),
    ],
)
async def test_transfer_rejections(h: Harness, body_kwargs: dict[str, Any], status: int, error: str) -> None:
    voucher_id = (await h.issue("tr"))["voucher_id"]
    response = await h.transfer(voucher_id, h.transfer_body("tr", **body_kwargs))
    assert (response.status_code, error_of(response)) == (status, error)
    assert (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()["delegation"] is None


async def test_transfer_and_redeem_request_shapes(h: Harness) -> None:
    voucher_id = (await h.issue("shape"))["voucher_id"]
    assert (await h.transfer(voucher_id, {**h.transfer_body("shape"), "hop": 1})).status_code == 422
    assert (await h.transfer(voucher_id, {**h.transfer_body("shape"), "cap_sompi": 0})).status_code == 422
    assert (await h.redeem(voucher_id, {**h.redeem_body("shape", HOLDER), "sequence": 0})).status_code == 422
    assert (
        await h.redeem(voucher_id, {**h.redeem_body("shape", HOLDER), "seller_pubkey": SELLER.hex})
    ).status_code == 422
    assert (await h.transfer("cvv_" + "4" * 32, h.transfer_body("shape"))).status_code == 404
    assert (await h.redeem("cvv_" + "4" * 32, h.redeem_body("shape", HOLDER))).status_code == 404


async def test_redeem_amount_rules(h: Harness) -> None:
    voucher_id = (await h.issue("amt"))["voucher_id"]
    low = await h.redeem(voucher_id, h.redeem_body("amt", HOLDER, 39_999_999))
    assert (low.status_code, error_of(low)) == (422, "below_min_out")
    over = await h.redeem(voucher_id, h.redeem_body("amt", HOLDER, VOUCHER_AMOUNT + 1))
    assert (over.status_code, error_of(over)) == (422, "over_capacity")
    assert (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()["status"] == "active"


async def test_concurrent_transfers_and_redeems_have_one_winner(h: Harness) -> None:
    voucher_id = (await h.issue("vrace"))["voucher_id"]
    transfers = await asyncio.gather(
        h.transfer(voucher_id, h.transfer_body("vrace", sub=SUB_AGENT)),
        h.transfer(voucher_id, h.transfer_body("vrace", sub=SUB_AGENT_2)),
        h.transfer(voucher_id, h.transfer_body("vrace", sub=SUB_AGENT)),
    )
    assert [r.status_code for r in transfers].count(200) == 1
    winner = (await h.get(f"/v1/covenants/vouchers/{voucher_id}")).json()["active_redeemer_pubkey"]
    key = SUB_AGENT if winner == SUB_AGENT.hex else SUB_AGENT_2
    redeems = await asyncio.gather(
        *(h.redeem(voucher_id, h.redeem_body("vrace", key, 50_000_000 + i)) for i in range(4))
    )
    assert [r.status_code for r in redeems].count(200) == 1
    assert all(r.status_code in {200, 409} for r in redeems)


# ---------------------------------------------------------------- locking


async def test_lock_release_is_compare_and_delete(h: Harness) -> None:
    await h.redis.set("lock:x", "mine", ex=60)
    assert await release_if_equal(h.redis, "lock:x", "someone-else") is False
    assert await h.redis.get("lock:x") == "mine"
    assert await release_if_equal(h.redis, "lock:x", "mine") is True
    assert await h.redis.get("lock:x") is None


async def test_lock_release_lua_path_when_scripting_is_available() -> None:
    pytest.importorskip("lupa")
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    await client.set("k", "tok")
    assert await release_if_equal(client, "k", "other") is False
    assert await release_if_equal(client, "k", "tok") is True
    assert await client.get("k") is None
    await client.aclose()


async def test_held_lock_is_409_busy_with_retry_after(h: Harness) -> None:
    voucher_id = (await h.issue("locked"))["voucher_id"]
    lock = f"{cr.LOCK_PREFIX}voucher:{voucher_id}"
    await h.redis.set(lock, "another-request", ex=30)
    blocked = await h.redeem(voucher_id, h.redeem_body("locked", HOLDER))
    assert (blocked.status_code, error_of(blocked)) == (409, "busy")
    assert blocked.headers["retry-after"] == "1"
    assert await h.redis.get(lock) == "another-request"


# ---------------------------------------------------------------- Round 3: M5 squatting, slash of unverified stakes


def attacker_stream_body(label: str) -> dict[str, Any]:
    """The attacker uses OTHER as the buyer of the victim's covenant id."""
    digest = registration_digest_streaming(cid(label), OTHER.pub, SELLER.pub, CAPACITY)
    return {
        "buyer_pubkey": OTHER.hex,
        "seller_pubkey": SELLER.hex,
        "covenant_id": cid(label).hex(),
        "capacity_sompi": CAPACITY,
        "buyer_sig": OTHER.sign(digest),
    }


def attacker_issue_body(label: str) -> dict[str, Any]:
    digest = registration_digest_voucher(cid(label), OTHER.pub, HOLDER.pub, SELLER.pub, VOUCHER_AMOUNT)
    return {
        "issuer_pubkey": OTHER.hex,
        "holder_pubkey": HOLDER.hex,
        "seller_pubkey": SELLER.hex,
        "covenant_id": cid(label).hex(),
        "amount_sompi": VOUCHER_AMOUNT,
        "issuer_sig": OTHER.sign(digest),
    }


async def test_streaming_covenant_id_cannot_be_squatted_by_another_buyer(h: Harness) -> None:
    path = "/v1/covenants/streaming/register"
    squat = await h.post(path, attacker_stream_body("squat-s"))
    assert squat.status_code == 201
    owner = await h.post(path, h.stream_body("squat-s"))
    assert owner.status_code == 201, owner.text
    assert owner.json()["buyer_pubkey"] == BUYER.hex
    again = await h.post(path, h.stream_body("squat-s"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    attacker_again = await h.post(path, attacker_stream_body("squat-s"))
    assert (attacker_again.status_code, error_of(attacker_again)) == (409, "covenant_id_registered")
    races = await asyncio.gather(*(h.post(path, h.stream_body("squat-s-race")) for _ in range(4)))
    assert sorted(r.status_code for r in races) == [201, 409, 409, 409]


async def test_voucher_covenant_id_cannot_be_squatted_by_another_issuer(h: Harness) -> None:
    path = "/v1/covenants/vouchers/issue"
    assert (await h.post(path, attacker_issue_body("squat-v"))).status_code == 201
    owner = await h.post(path, h.issue_body("squat-v"))
    assert owner.status_code == 201, owner.text
    assert owner.json()["issuer_pubkey"] == ISSUER.hex
    again = await h.post(path, h.issue_body("squat-v"))
    assert (again.status_code, error_of(again)) == (409, "covenant_id_registered")
    attacker_again = await h.post(path, attacker_issue_body("squat-v"))
    assert (attacker_again.status_code, error_of(attacker_again)) == (409, "covenant_id_registered")


async def test_unverified_staking_cannot_squat_a_funded_nodes_slug_or_covenant_id(h: Harness) -> None:
    path = "/v1/covenants/staking/register"
    squat = await h.post(path, h.stake_body("victim", slug="victim-node", node=OTHER, funded=False))
    assert squat.status_code == 201, squat.text
    assert squat.json()["funding_verified"] is False
    # The same attacker cannot pile up identical unverified registrations either.
    dup = await h.post(path, h.stake_body("victim", slug="victim-node", node=OTHER, funded=False))
    assert (dup.status_code, error_of(dup)) == (409, "covenant_id_registered")

    real = await h.post(path, h.stake_body("victim", slug="victim-node"))
    assert real.status_code == 201, real.text
    vault = real.json()
    assert vault["funding_verified"] is True
    assert vault["node_pubkey"] == NODE.hex
    listed = (await h.get("/v1/covenants/staking")).json()
    assert [v["vault_id"] for v in listed["vaults"]] == [vault["vault_id"]]

    same_slug = await h.post(path, h.stake_body("another", slug="victim-node"))
    assert (same_slug.status_code, error_of(same_slug)) == (409, "node_slug_taken")
    same_cov = await h.post(path, h.stake_body("victim", slug="fresh-slug"))
    assert (same_cov.status_code, error_of(same_cov)) == (409, "covenant_id_registered")
    await assert_all_keys_expire(h.redis)


async def test_verified_staking_blocks_later_unverified_duplicates_of_the_same_node(h: Harness) -> None:
    await h.stake("order", slug="order-node")
    later = await h.post("/v1/covenants/staking/register", h.stake_body("order", slug="order-node", funded=False))
    assert later.status_code == 201  # scoped to the unverified namespace; never listed
    assert (await h.get("/v1/covenants/staking")).json()["total"] == 1


async def test_unverified_staking_vault_cannot_be_slashed(h: Harness) -> None:
    vault = await h.stake("unv-slash", funded=False)
    response = await h.post(
        f"/v1/covenants/staking/{vault['vault_id']}/slash-proof",
        h.slash_body("unv-slash", b"" * 32, b"" * 32, b"" * 32),
    )
    assert (response.status_code, error_of(response)) == (409, "funding_unverified")
    state = (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()
    assert (state["status"], state["fraud_proof"]) == ("active", None)
    assert await h.redis.keys(cr.LOCK_PREFIX + "*") == []


# ---------------------------------------------------------------- M-2: staking UTXO freshness (node UTXO index)


async def test_unspent_utxo_with_matching_covenant_id_is_verified(h: Harness) -> None:
    vault = await h.stake("fresh", slug="fresh")
    assert (vault["status"], vault["funding_verified"]) == ("active", True)
    got = (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()
    assert (got["status"], got["funding_verified"], got["spent_at"]) == ("active", True, None)


@pytest.mark.parametrize("covenant", [None, "", "ab" * 32])
async def test_wrong_or_missing_onchain_covenant_id_fails_closed(h: Harness, covenant: str | None) -> None:
    body = h.stake_body("cvid", slug="cvid")
    h.lookup.fund("cvid", staking_spk(), STAKE, covenant_id=covenant)
    response = await h.post("/v1/covenants/staking/register", body)
    assert (response.status_code, error_of(response)) == (422, "funding_covenant_mismatch")
    assert await h.redis.keys(cr.CLAIM_PREFIX + "*") == []
    assert await h.redis.zcard(STAKING_INDEX_ALL) == 0


async def test_spent_utxo_at_registration_is_rejected(h: Harness) -> None:
    body = h.stake_body("gone", slug="gone")
    h.lookup.spend(body["funding_txid"], body["funding_index"])
    response = await h.post("/v1/covenants/staking/register", body)
    assert (response.status_code, error_of(response)) == (422, "funding_not_found")
    assert await h.redis.zcard(STAKING_INDEX_ALL) == 0


async def test_previously_verified_vault_later_spent_is_demoted_on_get(h: Harness) -> None:
    vault = await h.stake("unbond", slug="unbond")
    h.lookup.spend(vault["funding_txid"], vault["funding_index"])
    got = await h.get(f"/v1/covenants/staking/{vault['vault_id']}")
    assert got.status_code == 200
    assert_no_store(got)
    data = got.json()
    assert (data["status"], data["funding_verified"]) == ("spent", False)
    assert data["spent_at"] is not None
    stored = json.loads(await h.redis.get(cr.STAKING_PREFIX + vault["vault_id"]))
    assert (stored["status"], stored["funding_verified"]) == ("spent", False)
    for index in (STAKING_INDEX_ALL, STAKING_INDEX_ACTIVE, STAKING_INDEX_SLASHABLE):
        assert await h.redis.zscore(index, vault["vault_id"]) is None
    for query in ("", "?status=active", "?status=slashable"):
        assert (await h.get("/v1/covenants/staking" + query)).json()["vaults"] == []
    await assert_all_keys_expire(h.redis)


async def test_previously_verified_vault_later_spent_is_dropped_from_listing(h: Harness) -> None:
    live = await h.stake("live", slug="live")
    spent = await h.stake("spent", slug="spent")
    h.lookup.spend(spent["funding_txid"], spent["funding_index"])
    for query in ("", "?status=active"):
        listed = (await h.get("/v1/covenants/staking" + query)).json()
        assert [v["vault_id"] for v in listed["vaults"]] == [live["vault_id"]]
        assert listed["total"] == 1
    data = (await h.get(f"/v1/covenants/staking/{spent['vault_id']}")).json()
    assert (data["status"], data["funding_verified"]) == ("spent", False)


async def test_utxo_replaced_by_other_covenant_or_amount_is_spent(h: Harness) -> None:
    vault = await h.stake("swap", slug="swap")
    h.lookup.fund("swap", staking_spk(), STAKE, covenant_id="cd" * 32)
    data = (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()
    assert (data["status"], data["funding_verified"]) == ("spent", False)


@pytest.mark.parametrize("setup", ["error", "missing"])
async def test_staking_reads_fail_closed_when_utxo_index_unavailable(h: Harness, setup: str) -> None:
    vault = await h.stake("down", slug="down")
    if setup == "error":
        h.lookup.error = ConnectionError("node down")
    else:
        h.app.dependency_overrides[get_covenants_utxo_index] = lambda: None
    for path in (f"/v1/covenants/staking/{vault['vault_id']}", "/v1/covenants/staking"):
        response = await h.get(path)
        assert (response.status_code, error_of(response)) == (503, "funding_lookup_unavailable")
    stored = json.loads(await h.redis.get(cr.STAKING_PREFIX + vault["vault_id"]))
    assert stored["status"] == "active"  # never demoted (or reported live) on an unavailable index


async def test_unverified_reads_need_no_utxo_index(h: Harness) -> None:
    vault = await h.stake("nofund", slug="nofund", funded=False)
    h.app.dependency_overrides[get_covenants_utxo_index] = lambda: None
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).status_code == 200
    assert (await h.get("/v1/covenants/staking")).status_code == 200


def test_utxo_index_dependency_uses_the_gateways_own_engine() -> None:
    class Engine:
        async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
            return []

    class State:
        engine: Any = Engine()

    class App:
        state = State()

    class Req:
        app = App()

    assert cr.get_covenants_utxo_index(Req()) is Req.app.state.engine  # type: ignore[arg-type]
    Req.app.state.engine = object()
    assert cr.get_covenants_utxo_index(Req()) is None  # type: ignore[arg-type]


async def test_spent_vault_refuses_slash_proof(h: Harness) -> None:
    vault = await h.stake("spentslash", slug="spentslash")
    h.lookup.spend(vault["funding_txid"], vault["funding_index"])
    assert (await h.get(f"/v1/covenants/staking/{vault['vault_id']}")).json()["status"] == "spent"
    slash = h.slash_body("spentslash", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", slash)
    assert (response.status_code, error_of(response)) == (409, "vault_spent")


async def test_slashable_vault_whose_utxo_is_spent_leaves_the_slashable_listing(h: Harness) -> None:
    vault = await h.stake("slashed", slug="slashed")
    slash = h.slash_body("slashed", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    assert (await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", slash)).status_code == 200
    listed = (await h.get("/v1/covenants/staking?status=slashable")).json()
    assert [v["vault_id"] for v in listed["vaults"]] == [vault["vault_id"]]
    h.lookup.spend(vault["funding_txid"], vault["funding_index"])
    assert (await h.get("/v1/covenants/staking?status=slashable")).json()["vaults"] == []


async def test_slash_proof_rechecks_the_live_utxo_without_a_prior_read(h: Harness) -> None:
    """L3: a vault spent on chain but not yet re-read must not flip to slashable via the slash proof."""
    vault = await h.stake("slash-live", slug="slash-live")
    h.lookup.spend(vault["funding_txid"], vault["funding_index"])
    slash = h.slash_body("slash-live", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", slash)
    assert (response.status_code, error_of(response)) == (409, "vault_spent")
    stored = json.loads(await h.redis.get(cr.STAKING_PREFIX + vault["vault_id"]))
    assert (stored["status"], stored["funding_verified"], stored["fraud_proof"]) == ("spent", False, None)
    assert (await h.get("/v1/covenants/staking?status=slashable")).json()["vaults"] == []


@pytest.mark.parametrize("mode", ["lookup_error", "no_index"])
async def test_slash_proof_fails_closed_when_the_node_is_unavailable(h: Harness, mode: str) -> None:
    vault = await h.stake("slash-down", slug="slash-down")
    if mode == "lookup_error":
        h.lookup.error = ConnectionError("node down")
    else:
        h.app.dependency_overrides[get_covenants_utxo_index] = lambda: None
    slash = h.slash_body("slash-down", b"\x01" * 32, b"\x02" * 32, b"\x03" * 32)
    response = await h.post(f"/v1/covenants/staking/{vault['vault_id']}/slash-proof", slash)
    assert (response.status_code, error_of(response)) == (503, "funding_lookup_unavailable")
    stored = json.loads(await h.redis.get(cr.STAKING_PREFIX + vault["vault_id"]))
    assert (stored["status"], stored["fraud_proof"]) == ("active", None)  # untouched, never slashable
