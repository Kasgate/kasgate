"""Wave 4 tests: KasRelay Upgrade + Fee v2 Milestone F2-4 + PR #185 bonus hardening."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from redis.exceptions import RedisError
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.bip340 import public_key_from_secret
from app.channel_gateway import min_closable_settled_sompi, vault_closable
from app.config import get_settings
from app.fees import (
    FEE_MIN_SOMPI,
    HEADER_FEE_VERSION,
    KASRELAY_DIRECT_L1_MIN_SOMPI,
    KASRELAY_FEE_BPS,
    MIN_VAULT_CLOSE_SOMPI,
    PAY_DIRECT_L1_MIN_SOMPI,
    PAY_FEE_BPS_DEFAULT,
    X402_DIRECT_L1_MIN_SOMPI,
    X402_FEE_BPS_V2,
    endpoint_x402_fee_bps,
    kasrelay_settlement_route,
    pay_fee_sompi,
    pay_settlement_route,
    percentage_fee_sompi,
    x402_settlement_route,
)
from app.models import Endpoint
from app.node_health import run_node_health_pass
from app.prepaid import PrepaidFundAndPayRequest, _prepaid_one_step_request_hash
from app.proxy import HEADER_IDEMPOTENCY_KEY, HEADER_IDEMPOTENT_REPLAY
from app.receipts import (
    ReceiptVerificationError,
    sign_receipt,
    verify_receipt,
)
from app.schemas import (
    HEADER_FAILED_DELIVERY_CREDIT,
    HEADER_PAYMENT_REQUIRED,
    HEADER_PAYMENT_RESPONSE,
    HEADER_PAYMENT_SIGNATURE,
    PaymentRequired,
    PaymentRequiredEnvelope,
    compute_fee_split,
)
from tests.conftest import (
    PAYER_ADDRESS,
    Seed,
    SettingsOverride,
    Upstream,
    make_signature_header,
)
from tests.test_api import bearer, endpoint_payload
from tests.test_node_health import INFO, Recorder

RECEIPT_SECRET_HEX = "11" * 32
RECEIPT_PUBKEY_HEX = public_key_from_secret(bytes.fromhex(RECEIPT_SECRET_HEX)).hex()
V2 = {HEADER_FEE_VERSION: "2"}


async def _create_kasrelay_endpoint(
    client: httpx.AsyncClient,
    seeded: Seed,
    slug: str,
    *,
    price_sompi: int = 2_000_000_000,
    is_public_listed: bool = True,
    upstream_url: str = "https://api.upstream.test/v1",
) -> dict[str, Any]:
    resp = await client.post(
        "/v1/endpoints",
        json=endpoint_payload(
            slug=slug,
            agent_roles=["kaspa-node"],
            price_sompi=price_sompi,
            upstream_url=upstream_url,
            is_public_listed=is_public_listed,
        ),
        headers=bearer(seeded),
    )
    assert resp.status_code == 201, resp.text
    return resp.json()  # type: ignore[no-any-return]


# ---------------------------------------------------------------- 1. Fee v2 Milestone F2-4 exact sompi math


def test_fee_v2_milestone_f2_4_exact_sompi_and_boundaries() -> None:
    # KasRelay 1.5% (150 bps) with 0.2 KAS minimum fee output
    assert KASRELAY_FEE_BPS == 150
    assert FEE_MIN_SOMPI == 20_000_000
    assert MIN_VAULT_CLOSE_SOMPI == 41_000_000
    assert min_closable_settled_sompi() == 41_000_000
    assert not vault_closable(40_999_999)
    assert vault_closable(41_000_000)

    # 20 KAS boundary
    assert X402_DIRECT_L1_MIN_SOMPI == 2_000_000_000
    assert KASRELAY_DIRECT_L1_MIN_SOMPI == 2_000_000_000
    assert compute_fee_split(2_000_000_000, fee_bps=X402_FEE_BPS_V2).fee_sompi == 20_000_000  # 1.0% = 0.2 KAS
    assert compute_fee_split(2_000_000_000, fee_bps=KASRELAY_FEE_BPS).fee_sompi == 30_000_000  # 1.5% = 0.3 KAS
    assert compute_fee_split(1_000_000_000, fee_bps=KASRELAY_FEE_BPS).fee_sompi == 20_000_000  # 0.2 KAS floor
    assert x402_settlement_route(2_000_000_000) == "direct_l1"
    assert x402_settlement_route(1_999_999_999) == "vault_voucher"
    assert kasrelay_settlement_route(2_000_000_000) == "direct-l1"
    assert kasrelay_settlement_route(1_999_999_999) == "vault"
    assert kasrelay_settlement_route(5_000_000_000, prepaid_only=True) == "vault"

    # 26.67 KAS boundary for KasGate Pay 0.75%
    assert PAY_FEE_BPS_DEFAULT == 75
    assert PAY_DIRECT_L1_MIN_SOMPI == 2_667_000_000
    assert pay_fee_sompi(PAY_DIRECT_L1_MIN_SOMPI, 75, 20_000_000) == 20_002_500
    assert pay_fee_sompi(2_666_666_533, 75, 20_000_000) == 0  # waived under 0.2 KAS threshold
    assert pay_settlement_route(PAY_DIRECT_L1_MIN_SOMPI) == "direct_l1"
    assert pay_settlement_route(PAY_DIRECT_L1_MIN_SOMPI - 1) == "vault_voucher"

    # Endpoint role rate selection
    assert endpoint_x402_fee_bps(["kaspa-node"], version=2) == 150
    assert endpoint_x402_fee_bps(["kaspa-node"], version=1) == 150
    assert endpoint_x402_fee_bps(["data"], version=2) == 100
    assert endpoint_x402_fee_bps([], version=2) == 100
    assert percentage_fee_sompi(10_000_000_000, KASRELAY_FEE_BPS, FEE_MIN_SOMPI) == 150_000_000


# ---------------------------------------------------------------- 2. Enriched KasRelay 402 challenge


async def test_kasrelay_402_challenge_enrichment_and_150_bps_billing(client: httpx.AsyncClient, seeded: Seed) -> None:
    await _create_kasrelay_endpoint(client, seeded, "kr-l1", price_sompi=2_500_000_000)
    await _create_kasrelay_endpoint(client, seeded, "kr-vault", price_sompi=1_000_000_000)

    # Under X-KasGate-Fee-Version: 2, standard endpoint gets 100 bps, KasRelay gets 150 bps + kasrelay metadata
    std_res = await client.get("/p/weather", headers=V2)
    assert std_res.status_code == 402
    std_env = PaymentRequiredEnvelope.from_header(std_res.headers[HEADER_PAYMENT_REQUIRED])
    assert std_env.v1_terms().fee_bps == 100
    assert std_env.kasrelay() is None

    l1_res = await client.get("/p/kr-l1", headers=V2)
    assert l1_res.status_code == 402
    l1_env = PaymentRequiredEnvelope.from_header(l1_res.headers[HEADER_PAYMENT_REQUIRED])
    l1_terms = l1_env.v1_terms()
    assert l1_terms.fee_bps == 150
    expected_l1_split = compute_fee_split(2_500_000_000, fee_bps=150)
    kr_l1 = l1_env.kasrelay()
    assert kr_l1 is not None
    assert kr_l1.unit_price_sompi == 2_500_000_000
    assert kr_l1.settlement_route == "direct-l1"
    assert kr_l1.nonce == l1_terms.nonce
    assert kr_l1.ttl_seconds >= 1
    assert kr_l1.operator_share_sompi == expected_l1_split.merchant_sompi
    assert kr_l1.platform_fee_sompi == expected_l1_split.fee_sompi
    assert kr_l1.fee_bps == 150
    assert kr_l1.network_fee_policy == "pass_through_at_cost"
    # Mirrored in 402 JSON body extensions.kasgate.kasrelay
    assert l1_res.json()["extensions"]["kasgate"]["kasrelay"]["fee_bps"] == 150

    vault_res = await client.get("/p/kr-vault", headers=V2)
    assert vault_res.status_code == 402
    vault_env = PaymentRequiredEnvelope.from_header(vault_res.headers[HEADER_PAYMENT_REQUIRED])
    kr_vault = vault_env.kasrelay()
    assert kr_vault is not None
    assert kr_vault.settlement_route == "vault"
    assert kr_vault.platform_fee_sompi == FEE_MIN_SOMPI
    assert kr_vault.operator_share_sompi == 1_000_000_000 - FEE_MIN_SOMPI


# ---------------------------------------------------------------- 3. Proof-of-delivery receipts


async def test_kasrelay_proof_of_delivery_receipt_binds_sha256_and_bytes(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_SECRET_HEX)
    await _create_kasrelay_endpoint(client, seeded, "kr-pod", price_sompi=2_000_000_000)

    # Challenge -> pay KasRelay endpoint
    ch = await client.get("/p/kr-pod", headers=V2)
    req_terms = PaymentRequired.from_header(ch.headers[HEADER_PAYMENT_REQUIRED])
    txid = "ab" * 32
    sig = make_signature_header(txid, req_terms.nonce)
    paid = await client.get("/p/kr-pod", headers={**V2, HEADER_PAYMENT_SIGNATURE: sig})
    assert paid.status_code == 200
    pr = json.loads(base64.b64decode(paid.headers[HEADER_PAYMENT_RESPONSE]))
    receipt = pr["extensions"]["kasgate"]["receipt"]
    body = paid.content

    assert receipt["response_sha256"] == hashlib.sha256(body).hexdigest()
    assert receipt["response_bytes"] == len(body)

    # Exact verification succeeds
    verified = verify_receipt(
        receipt,
        pubkeys=RECEIPT_PUBKEY_HEX,
        network=get_settings().kaspa_network,
        response_body=body,
    )
    assert verified["response_bytes"] == len(body)

    # 1-byte body tamper fails verification
    tampered_body = bytearray(body)
    tampered_body[0] ^= 0x01
    with pytest.raises(ReceiptVerificationError, match="response_sha256"):
        verify_receipt(
            receipt,
            pubkeys=RECEIPT_PUBKEY_HEX,
            network=get_settings().kaspa_network,
            response_body=bytes(tampered_body),
        )

    # Tampered response_bytes in receipt fails BIP-340 signature verification
    tampered_receipt = {**receipt, "response_bytes": len(body) + 1}
    with pytest.raises(ReceiptVerificationError, match="gateway_signature"):
        verify_receipt(
            tampered_receipt,
            pubkeys=RECEIPT_PUBKEY_HEX,
            network=get_settings().kaspa_network,
            response_body=body,
        )

    # Non-KasRelay endpoint omits response_bytes (100% backward compatible)
    ch_std = await client.get("/p/weather", headers=V2)
    std_terms = PaymentRequired.from_header(ch_std.headers[HEADER_PAYMENT_REQUIRED])
    paid_std = await client.get(
        "/p/weather",
        headers={**V2, HEADER_PAYMENT_SIGNATURE: make_signature_header("cd" * 32, std_terms.nonce)},
    )
    assert paid_std.status_code == 200
    std_pr = json.loads(base64.b64decode(paid_std.headers[HEADER_PAYMENT_RESPONSE]))
    assert "response_bytes" not in std_pr["extensions"]["kasgate"]["receipt"]


def test_sign_and_verify_receipt_response_bytes_unit(override_settings: SettingsOverride) -> None:
    override_settings(receipt_signing_key=RECEIPT_SECRET_HEX)
    body = b'{"blockCount":123456}'
    receipt = sign_receipt(
        get_settings(),
        endpoint_slug="kr-node",
        request_sha256="11" * 32,
        response_sha256=hashlib.sha256(body).hexdigest(),
        response_status=200,
        txid="22" * 32,
        response_bytes=len(body),
    )
    assert receipt is not None
    assert receipt["response_bytes"] == len(body)
    verify_receipt(receipt, pubkeys=RECEIPT_PUBKEY_HEX, network="kaspa:testnet-10", response_body=body)
    with pytest.raises(ReceiptVerificationError):
        verify_receipt(receipt, pubkeys=RECEIPT_PUBKEY_HEX, network="kaspa:testnet-10", response_body=body + b" ")


# ---------------------------------------------------------------- 4. Idempotent safe retries


async def test_kasrelay_idempotency_key_concurrent_replay_conflict_and_fail_closed(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(receipt_signing_key=RECEIPT_SECRET_HEX)
    await _create_kasrelay_endpoint(client, seeded, "kr-idemp", price_sompi=2_000_000_000)

    # Invalid Idempotency-Key -> 400
    bad = await client.get(
        "/p/kr-idemp",
        headers={
            **V2,
            HEADER_PAYMENT_SIGNATURE: make_signature_header("ef" * 32, "aa" * 16),
            HEADER_IDEMPOTENCY_KEY: "bad key with spaces!",
        },
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_idempotency_key"

    # Valid paid call + concurrent retry with same Idempotency-Key -> settled ONCE, replay returns cached outcome
    ch = await client.get("/p/kr-idemp", headers=V2)
    nonce = PaymentRequired.from_header(ch.headers[HEADER_PAYMENT_REQUIRED]).nonce
    sig = make_signature_header("33" * 32, nonce)
    headers = {**V2, HEADER_PAYMENT_SIGNATURE: sig, HEADER_IDEMPOTENCY_KEY: "kr-retry-key-001"}

    r1, r2 = await asyncio.gather(
        client.get("/p/kr-idemp", headers=headers),
        client.get("/p/kr-idemp", headers=headers),
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.content == r2.content
    assert len(upstream.requests) == 1
    assert {r1.headers.get(HEADER_IDEMPOTENT_REPLAY), r2.headers.get(HEADER_IDEMPOTENT_REPLAY)} == {None, "true"}

    # Same Idempotency-Key with different path/query -> 409 idempotency_conflict
    conflict = await client.get(
        "/p/kr-idemp?different=1",
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "idempotency_conflict"

    # Redis lock error -> fail closed 503
    original_set = redis.set
    redis.set = AsyncMock(side_effect=RedisError("redis down"))
    try:
        fail_closed = await client.get(
            "/p/kr-idemp",
            headers={**V2, HEADER_PAYMENT_SIGNATURE: sig, HEADER_IDEMPOTENCY_KEY: "kr-redis-err-key"},
        )
        assert fail_closed.status_code == 503
        assert fail_closed.json()["error"] == "service_unavailable"
    finally:
        redis.set = original_set


# ---------------------------------------------------------------- 5. Partial-failure refund safety


async def test_kasrelay_partial_failure_timeout_5xx_and_truncated_body_no_double_charge(
    client: httpx.AsyncClient,
    seeded: Seed,
    upstream: Upstream,
    override_settings: SettingsOverride,
) -> None:
    override_settings(redelivery_max_attempts=1)
    await _create_kasrelay_endpoint(client, seeded, "kr-fail", price_sompi=2_000_000_000)

    # 1) Upstream 500 -> failed-delivery credit issued; idempotent retry does NOT double-charge
    upstream.handler = lambda _req: httpx.Response(500, text="boom")
    ch1 = await client.get("/p/kr-fail", headers=V2)
    n1 = PaymentRequired.from_header(ch1.headers[HEADER_PAYMENT_REQUIRED]).nonce
    h1 = {
        **V2,
        HEADER_PAYMENT_SIGNATURE: make_signature_header("44" * 32, n1),
        HEADER_IDEMPOTENCY_KEY: "kr-fail-500",
    }
    res500 = await client.get("/p/kr-fail", headers=h1)
    assert res500.status_code == 500
    assert HEADER_FAILED_DELIVERY_CREDIT in res500.headers
    retry500 = await client.get("/p/kr-fail", headers=h1)
    assert retry500.status_code == 500
    assert retry500.headers.get(HEADER_IDEMPOTENT_REPLAY) == "true"
    assert len(upstream.requests) == 1

    # 2) Upstream timeout -> 502 with failed-delivery credit
    def _timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    upstream.handler = _timeout
    ch2 = await client.get("/p/kr-fail", headers=V2)
    n2 = PaymentRequired.from_header(ch2.headers[HEADER_PAYMENT_REQUIRED]).nonce
    res_to = await client.get(
        "/p/kr-fail", headers={**V2, HEADER_PAYMENT_SIGNATURE: make_signature_header("55" * 32, n2)}
    )
    assert res_to.status_code == 502
    assert HEADER_FAILED_DELIVERY_CREDIT in res_to.headers

    # 3) Truncated upstream response (Content-Length mismatch) -> 502 with failed-delivery credit
    upstream.handler = lambda _req: httpx.Response(
        200,
        content=b"short",
        headers={"Content-Length": "999", "Content-Type": "application/json"},
    )
    ch3 = await client.get("/p/kr-fail", headers=V2)
    n3 = PaymentRequired.from_header(ch3.headers[HEADER_PAYMENT_REQUIRED]).nonce
    res_tr = await client.get(
        "/p/kr-fail", headers={**V2, HEADER_PAYMENT_SIGNATURE: make_signature_header("66" * 32, n3)}
    )
    assert res_tr.status_code == 502
    assert HEADER_FAILED_DELIVERY_CREDIT in res_tr.headers


# ---------------------------------------------------------------- 6. GET /.well-known/kasrelay.json


async def test_well_known_kasrelay_manifest_matches_directory_and_hides_unlisted(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    redis: Any,
) -> None:
    await _create_kasrelay_endpoint(client, seeded, "kr-pub-synced", price_sompi=2_000_000_000, is_public_listed=True)
    await _create_kasrelay_endpoint(client, seeded, "kr-pub-syncing", price_sompi=1_000_000_000, is_public_listed=True)
    await _create_kasrelay_endpoint(client, seeded, "kr-unlisted", price_sompi=2_000_000_000, is_public_listed=False)
    await _create_kasrelay_endpoint(client, seeded, "kr-inactive", price_sompi=2_000_000_000, is_public_listed=True)

    # Deactivate kr-inactive directly
    async with sessionmaker() as s:
        await s.execute(update(Endpoint).where(Endpoint.slug == "kr-inactive").values(is_active=False))
        await s.commit()

    # Probe node health: kr-pub-synced -> Synced, kr-pub-syncing -> Syncing
    async def _probe(req: httpx.Request) -> httpx.Response:
        if "kr-pub-synced" in str(req.url):
            return httpx.Response(200, json=INFO)
        return httpx.Response(200, json={**INFO, "isSynced": False})

    rec = Recorder(handler=_probe)
    # Set distinct upstream URLs so probe distinguishes them
    async with sessionmaker() as s:
        await s.execute(
            update(Endpoint)
            .where(Endpoint.slug == "kr-pub-synced")
            .values(upstream_url="https://kr-pub-synced.node.example.com")
        )
        await s.execute(
            update(Endpoint)
            .where(Endpoint.slug == "kr-pub-syncing")
            .values(upstream_url="https://kr-pub-syncing.node.example.com")
        )
        await s.commit()
    async with rec.client() as probe_client:
        await run_node_health_pass(sessionmaker, redis, probe_client, interval=60, now=1_700_000_000.0)

    manifest_res = await client.get("/.well-known/kasrelay.json")
    assert manifest_res.status_code == 200
    manifest = manifest_res.json()
    dir_res = await client.get("/v1/directory", params={"role": "kaspa-node"})
    assert dir_res.status_code == 200
    dir_slugs = [e["slug"] for e in dir_res.json()["endpoints"]]

    assert manifest["schema_version"] == "kasrelay-manifest-v1"
    assert manifest["platform_fee_bps"] == 150
    assert manifest["min_fee_sompi"] == FEE_MIN_SOMPI
    assert manifest["min_vault_close_sompi"] == MIN_VAULT_CLOSE_SOMPI
    assert manifest["network"] == get_settings().kaspa_network

    nodes = {n["slug"]: n for n in manifest["nodes"]}
    assert list(nodes.keys()) == dir_slugs
    assert set(nodes.keys()) == {"kr-pub-synced", "kr-pub-syncing"}
    assert "kr-unlisted" not in nodes
    assert "kr-inactive" not in nodes
    assert "weather" not in nodes

    assert nodes["kr-pub-synced"]["health"]["status"] == "Synced"
    assert nodes["kr-pub-synced"]["settlement_route"] == "direct-l1"
    assert nodes["kr-pub-synced"]["fee_bps"] == 150
    assert "on_chain" in nodes["kr-pub-synced"]["payment_modes"]
    assert "prepaid" in nodes["kr-pub-synced"]["payment_modes"]

    assert nodes["kr-pub-syncing"]["health"]["status"] == "Syncing"
    assert nodes["kr-pub-syncing"]["settlement_route"] == "vault"


# ---------------------------------------------------------------- 7. Bonus PR #185 hardening


def test_prepaid_one_step_request_hash_includes_canonical_headers() -> None:
    now = datetime.now(UTC) + timedelta(minutes=5)
    base = PrepaidFundAndPayRequest(
        slug="weather",
        method="POST",
        path="/p/weather/query",
        headers={"X-Custom": "one", "Accept": "application/json"},
        debit_nonce="cc" * 16,
        debit_expires_at=now,
        debit_signature="dd" * 64,
        idempotency_key="one-step-hdr-test",
    )
    same_case_diff_order = base.model_copy(update={"headers": {"accept": "application/json", "x-custom": "one"}})
    diff_header_val = base.model_copy(update={"headers": {"X-Custom": "two", "Accept": "application/json"}})

    h1 = _prepaid_one_step_request_hash(
        tx_id="aa" * 32, deposit_nonce="bb" * 16, payer_address=PAYER_ADDRESS, payload=base, body_hash="00" * 32
    )
    h2 = _prepaid_one_step_request_hash(
        tx_id="aa" * 32,
        deposit_nonce="bb" * 16,
        payer_address=PAYER_ADDRESS,
        payload=same_case_diff_order,
        body_hash="00" * 32,
    )
    h3 = _prepaid_one_step_request_hash(
        tx_id="aa" * 32,
        deposit_nonce="bb" * 16,
        payer_address=PAYER_ADDRESS,
        payload=diff_header_val,
        body_hash="00" * 32,
    )
    assert h1 == h2
    assert h1 != h3


async def test_channel_one_step_fails_closed_503_on_virtual_daa_score_rpc_error(
    client: httpx.AsyncClient,
    seeded: Seed,
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    override_settings(channels_enabled=True, channel_merchant_key=RECEIPT_SECRET_HEX)

    from app import channel_gateway
    from app.deps import get_engine
    from tests.test_one_step_fund_and_pay import BUYER, BUYER_SECRET, CAPACITY, COVENANT, _make_voucher, signed

    # Enable channels on seeded weather endpoint
    res = await client.patch(
        f"/v1/endpoints/{seeded.endpoint_id}",
        json={"channels_enabled": True, "channel_price_sompi": 50_000_000},
        headers=bearer(seeded),
    )
    assert res.status_code == 200

    async def _fake_verify_open(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(
            covenant_id=COVENANT,
            capacity_sompi=CAPACITY,
            open_daa=100,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", _fake_verify_open)
    monkeypatch.setattr(channel_gateway, "get_channel_lookup", lambda _req: None)

    class _BrokenDaaEngine:
        async def virtual_daa_score(self) -> int:
            raise RuntimeError("kaspad rpc unreachable")

    client._transport.app.dependency_overrides[get_engine] = lambda: _BrokenDaaEngine()  # type: ignore[attr-defined]
    try:
        open_body = signed(
            {
                "slug": seeded.slug,
                "funding_txid": "34" * 32,
                "output_index": 0,
                "buyer_pubkey": BUYER,
                "capacity_sompi": CAPACITY,
                "first_voucher": _make_voucher(COVENANT, 1, 50_000_000),
                "idempotency_key": "idem-daa-fail-503",
            },
            BUYER_SECRET,
        )
        resp = await client.post("/v1/channels", json=open_body)
        assert resp.status_code == 503, resp.text
        assert resp.json()["error"] == "rpc_unavailable"
    finally:
        client._transport.app.dependency_overrides.pop(get_engine, None)  # type: ignore[attr-defined]
