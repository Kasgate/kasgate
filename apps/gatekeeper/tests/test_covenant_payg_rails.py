"""Wave 5.2 sign-off and adversarial red-team tests for covenant-backed pay-as-you-go GateKeeper rails."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import (
    ORIGIN_TOKEN_HEADER,
    CandidateRouterAdapter,
    GateKeeperApiSettings,
    create_app,
)
from gatekeeper.covenants import (
    COVENANT_NETWORK,
    DEFAULT_CLOSE_BUFFER_DAA,
    DEFAULT_VAULT_TIMEOUT_DAA,
    DIRECT_L1_CUTOFF_SOMPI,
    MIN_OUT_SOMPI,
    MIN_VAULT_CLOSE_SOMPI,
    ZERO_COVENANT_ID,
    BatchCloseRequest,
    ComputeVoucherDelegation,
    ComputeVoucherProof,
    CoopCloseRequest,
    CovenantError,
    CovenantPreflightError,
    CovenantStateError,
    CovenantVaultManager,
    RefundRequest,
    StreamingVoucherProof,
    VaultOpenRequest,
    VaultUtxoStatus,
    batch_voucher_digest,
    compute_delegation_digest,
    compute_voucher_digest,
    coop_close_digest,
    covenant_fee,
    covenant_settlement_figures,
    public_key_from_secret,
    refund_digest,
    sign_schnorr,
    streaming_state_digest,
)
from gatekeeper.router import (
    Candidate,
    PaymentMode,
    RouteError,
    RouteRequest,
    SmartRouter,
    TransportResponse,
)

ORIGIN_TOKEN = "t" * 40
BUYER_SECRET = bytes.fromhex("11" * 32)
SELLER_SECRET = bytes.fromhex("22" * 32)
AGENT_SECRET = bytes.fromhex("33" * 32)
ATTACKER_SECRET = bytes.fromhex("44" * 32)

BUYER_PUBKEY = public_key_from_secret(BUYER_SECRET).hex()
SELLER_PUBKEY = public_key_from_secret(SELLER_SECRET).hex()
AGENT_PUBKEY = public_key_from_secret(AGENT_SECRET).hex()
ATTACKER_PUBKEY = public_key_from_secret(ATTACKER_SECRET).hex()

COV_ID_1 = "aa" * 32
COV_ID_2 = "bb" * 32
UTXO_TXID = "cc" * 32


@dataclass
class FakeReservation:
    reservation_id: str


@dataclass
class MemorySpendGuard:
    next_id: int = 0
    reserved: dict[str, int] = field(default_factory=dict)
    committed: list[tuple[str, int]] = field(default_factory=list)
    released: list[str] = field(default_factory=list)

    def reserve(self, amount_sompi: int, *, memo: str = "") -> FakeReservation:
        self.next_id += 1
        rid = f"res-{self.next_id}"
        self.reserved[rid] = amount_sompi
        return FakeReservation(reservation_id=rid)

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> None:
        amt = self.reserved.pop(reservation_id)
        self.committed.append((reservation_id, actual_sompi if actual_sompi is not None else amt))

    def release(self, reservation_id: str) -> None:
        self.reserved.pop(reservation_id, None)
        self.released.append(reservation_id)


@dataclass
class StubUtxoProbe:
    unspent: bool = True
    utxo_sompi: int = 1_000_000_000
    current_daa: int = 100_000
    covenant_id: str = COV_ID_1
    fail_with: Exception | None = None
    delay_seconds: float = 0.0

    async def inspect_utxo(self, utxo_txid: str, utxo_vout: int, covenant_id: str) -> VaultUtxoStatus:
        if self.delay_seconds > 0:
            await asyncio.sleep(self.delay_seconds)
        if self.fail_with is not None:
            raise self.fail_with
        return VaultUtxoStatus(
            unspent=self.unspent,
            utxo_sompi=self.utxo_sompi,
            current_daa=self.current_daa,
            covenant_id=self.covenant_id,
        )


def make_open_req(
    *,
    vault_id: str = "vault-01",
    covenant_id: str = COV_ID_1,
    capacity_sompi: int = 1_000_000_000,
    expiry_daa: int = 100_000 + DEFAULT_VAULT_TIMEOUT_DAA,
    close_buffer_daa: int = DEFAULT_CLOSE_BUFFER_DAA,
    session_cap_sompi: int | None = None,
) -> VaultOpenRequest:
    return VaultOpenRequest(
        vault_id=vault_id,
        covenant_id=covenant_id,
        utxo_txid=UTXO_TXID,
        utxo_vout=0,
        buyer_pubkey=BUYER_PUBKEY,
        seller_pubkey=SELLER_PUBKEY,
        capacity_sompi=capacity_sompi,
        expiry_daa=expiry_daa,
        close_buffer_daa=close_buffer_daa,
        session_cap_sompi=session_cap_sompi,
    )


def sign_streaming_voucher(
    *,
    covenant_id: str,
    sequence: int,
    cumulative_settled_sompi: int,
    response_body: bytes,
    secret: bytes = BUYER_SECRET,
    include_batch_sig: bool = True,
) -> StreamingVoucherProof:
    resp_sha = hashlib.sha256(response_body).hexdigest()
    digest = streaming_state_digest(covenant_id, sequence, cumulative_settled_sompi, resp_sha)
    buyer_sig = sign_schnorr(digest, secret).hex()
    batch_sig: str | None = None
    if include_batch_sig:
        b_digest = batch_voucher_digest(covenant_id, sequence, sequence, cumulative_settled_sompi)
        batch_sig = sign_schnorr(b_digest, secret).hex()
    return StreamingVoucherProof(
        covenant_id=covenant_id,
        sequence=sequence,
        cumulative_settled_sompi=cumulative_settled_sompi,
        response_sha256=resp_sha,
        buyer_sig=buyer_sig,
        batch_voucher_sig=batch_sig,
    )


@dataclass
class StreamingVaultTransport:
    """Buyer-side non-custodial transport: signs cumulative state locally with buyer secret (zero L1 tx per call)."""

    manager: CovenantVaultManager
    buyer_secret: bytes = BUYER_SECRET
    l1_tx_count: int = 0
    calls: list[tuple[PaymentMode, int, str]] = field(default_factory=list)
    tamper_response_hash: bool = False
    forge_signature: bool = False
    override_covenant_id: str | None = None

    async def send(
        self, candidate: Candidate, mode: PaymentMode, amount_sompi: int, request: RouteRequest
    ) -> TransportResponse:
        self.calls.append((mode, amount_sompi, request.path))
        if mode == "on_chain":
            self.l1_tx_count += 1
            body = json.dumps({"mode": "on_chain", "path": request.path}).encode("utf-8")
            return TransportResponse(
                status_code=200,
                body=body,
                content_type="application/json",
                tx_id="dd" * 32,
            )

        vault_id = request.vault_id or candidate.covenant_vault_id
        assert vault_id is not None
        vault = self.manager.get_vault(vault_id)
        next_seq = vault.sequence + 1
        next_cumulative = vault.cumulative_settled_sompi + amount_sompi
        body = json.dumps({"ok": True, "seq": next_seq, "path": request.path}).encode("utf-8")

        signed_body = body + b"X" if self.tamper_response_hash else body
        signing_secret = ATTACKER_SECRET if self.forge_signature else self.buyer_secret
        voucher = sign_streaming_voucher(
            covenant_id=self.override_covenant_id or vault.covenant_id,
            sequence=next_seq,
            cumulative_settled_sompi=next_cumulative,
            response_body=signed_body,
            secret=signing_secret,
        )
        return TransportResponse(
            status_code=200,
            body=body,
            content_type="application/json",
            tx_id=None,
            covenant_voucher=voucher,
        )


def test_50_consecutive_paid_calls_through_route_zero_l1_txs_and_coop_close(tmp_path: Path) -> None:
    """Sign-off criterion: 50 consecutive paid calls through POST /v1/gatekeeper/route with zero per-call L1 txs."""
    probe = StubUtxoProbe(unspent=True, utxo_sompi=1_000_000_000, current_daa=100_000, covenant_id=COV_ID_1)
    manager = CovenantVaultManager(probe)
    guard = MemorySpendGuard()
    transport = StreamingVaultTransport(manager=manager)
    router = SmartRouter(
        guard,
        transport,
        max_spend_per_call_sompi=100_000_000,
        covenant_manager=manager,
    )
    candidate = Candidate(
        provider_url="https://relay-1.example.test",
        kind="kasrelay_node",
        healthy=True,
        price_sompi=1_000_000,  # 0.01 KAS per call (below 20 KAS direct-L1 cut-off)
        latency_ms=12.0,
        covenant_streaming_vault_available=True,
        covenant_vault_id="vault-50",
        on_chain_available=True,
    )

    async def get_candidates() -> list[Candidate]:
        return [candidate]

    settings = GateKeeperApiSettings(
        GATEKEEPER_DATA_DIR=tmp_path,
        GATEKEEPER_CANARY_ENABLED=False,
        GATEKEEPER_ORIGIN_TOKEN=ORIGIN_TOKEN,
    )
    application = create_app(
        settings,
        router=CandidateRouterAdapter(router, get_candidates),
        covenant_manager=manager,
        auto_wire=False,
    )
    headers = {ORIGIN_TOKEN_HEADER: ORIGIN_TOKEN}

    with TestClient(application) as client:
        # 1. Open vault via API
        open_resp = client.post(
            "/v1/gatekeeper/covenants/vaults",
            headers=headers,
            json=make_open_req(vault_id="vault-50", capacity_sompi=1_000_000_000).model_dump(),
        )
        assert open_resp.status_code == 200
        assert open_resp.json()["status"] == "open"

        # 2. Execute 50 consecutive paid calls through POST /v1/gatekeeper/route
        for i in range(1, 51):
            resp = client.post(
                "/v1/gatekeeper/route",
                headers=headers,
                json={
                    "method": "GET",
                    "path": f"v1/rpc/block/{i}",
                    "purpose": "covenant_stream_signoff",
                    "vault_id": "vault-50",
                },
            )
            assert resp.status_code == 200, resp.text
            payload = resp.json()
            assert payload["payment_mode"] == "covenant_streaming_vault"
            assert payload["amount_sompi"] == 1_000_000
            assert payload["covenant_vault_id"] == "vault-50"
            assert payload["covenant_sequence"] == i
            assert payload["covenant_cumulative_settled_sompi"] == i * 1_000_000
            expected_body = json.dumps({"ok": True, "seq": i, "path": f"v1/rpc/block/{i}"}).encode("utf-8")
            assert payload["response_sha256"] == hashlib.sha256(expected_body).hexdigest()

        # Zero per-call L1 transactions!
        assert transport.l1_tx_count == 0
        assert len(transport.calls) == 50

        # 3. Verify covenant health metrics (JSON + Prometheus)
        metrics_resp = client.get("/v1/gatekeeper/covenants/metrics")
        assert metrics_resp.status_code == 200
        m = metrics_resp.json()
        assert m["open_vaults"] == 1
        assert m["accepted_vouchers"] == 50
        assert m["total_settled_sompi"] == 50_000_000
        assert m["failed_preflight_checks"] == 0

        prom_resp = client.get("/v1/gatekeeper/covenants/metrics.prom")
        assert prom_resp.status_code == 200
        assert "gatekeeper_covenant_accepted_vouchers 50" in prom_resp.text

        # 4. Cooperative close at 50_000_000 sompi (0.50 KAS >= 0.41 KAS minimum)
        close_digest = coop_close_digest(COV_ID_1, 50, 50_000_000)
        close_resp = client.post(
            "/v1/gatekeeper/covenants/vaults/vault-50/coop-close",
            headers=headers,
            json={
                "final_sequence": 50,
                "settled_sompi": 50_000_000,
                "buyer_sig": sign_schnorr(close_digest, BUYER_SECRET).hex(),
                "seller_sig": sign_schnorr(close_digest, SELLER_SECRET).hex(),
            },
        )
        assert close_resp.status_code == 200
        settled = close_resp.json()
        assert settled["close_path"] == "coop_close"
        assert settled["status"] == "closed_coop"
        assert settled["settled_sompi"] == 50_000_000
        assert settled["treasury_fee_sompi"] == MIN_OUT_SOMPI  # 0.2 KAS floor
        assert settled["seller_sompi"] == 30_000_000
        assert settled["buyer_change_sompi"] == 948_000_000
        assert settled["miner_fee_sompi"] == 2_000_000

        m2 = client.get("/v1/gatekeeper/covenants/metrics").json()
        assert m2["open_vaults"] == 0
        assert m2["cooperative_closes"] == 1


@pytest.mark.asyncio
async def test_mode_selection_direct_l1_cutoff_and_prefer_vault() -> None:
    """Below 20 KAS selects covenant vault; >= 20 KAS prefers direct L1 unless prefer_vault=True."""
    probe = StubUtxoProbe(utxo_sompi=5_000_000_000)
    manager = CovenantVaultManager(probe)
    manager.open_vault(make_open_req(vault_id="vault-big", capacity_sompi=5_000_000_000))
    guard = MemorySpendGuard()
    transport = StreamingVaultTransport(manager=manager)
    router = SmartRouter(
        guard,
        transport,
        max_spend_per_call_sompi=3_000_000_000,
        covenant_manager=manager,
    )
    expensive_candidate = Candidate(
        provider_url="https://relay-big.example.test",
        kind="kasrelay_node",
        healthy=True,
        price_sompi=DIRECT_L1_CUTOFF_SOMPI,  # 20 KAS exact cut-off
        latency_ms=10.0,
        covenant_streaming_vault_available=True,
        covenant_vault_id="vault-big",
        on_chain_available=True,
    )

    # Without prefer_vault at 20 KAS -> direct on_chain
    r1 = await router.route(RouteRequest(path="heavy"), [expensive_candidate])
    assert r1.payment_mode == "on_chain"
    assert transport.l1_tx_count == 1

    # With prefer_vault=True at 20 KAS -> covenant_streaming_vault
    r2 = await router.route(RouteRequest(path="heavy", prefer_vault=True), [expensive_candidate])
    assert r2.payment_mode == "covenant_streaming_vault"
    assert r2.covenant_sequence == 1
    assert transport.l1_tx_count == 1


@pytest.mark.asyncio
async def test_preflight_fail_closed_refuses_before_signing() -> None:
    """Spent vault, RPC error, over-budget, insufficient allowance, and past close cut-off fail before signing."""
    probe = StubUtxoProbe(unspent=True, utxo_sompi=100_000_000, current_daa=100_000)
    manager = CovenantVaultManager(probe)
    manager.open_vault(
        make_open_req(
            vault_id="v-pf",
            capacity_sompi=100_000_000,
            expiry_daa=200_000,
            close_buffer_daa=36_000,
            session_cap_sompi=60_000_000,
        )
    )
    guard = MemorySpendGuard()
    transport = StreamingVaultTransport(manager=manager)
    router = SmartRouter(
        guard,
        transport,
        max_spend_per_call_sompi=80_000_000,
        covenant_manager=manager,
    )
    cand = Candidate(
        provider_url="https://relay-pf.example.test",
        kind="kasrelay_node",
        healthy=True,
        price_sompi=50_000_000,
        latency_ms=5.0,
        covenant_streaming_vault_available=True,
        covenant_vault_id="v-pf",
        on_chain_available=False,
    )

    # 1. Spent UTXO
    probe.unspent = False
    with pytest.raises(RouteError) as exc_info:
        await router.route(RouteRequest(vault_id="v-pf"), [cand])
    assert exc_info.value.code == "vault_utxo_spent"
    assert len(transport.calls) == 0

    # 2. RPC error -> fail closed
    probe.unspent = True
    probe.fail_with = RuntimeError("kaspad timeout")
    with pytest.raises(RouteError) as exc_info:
        await router.route(RouteRequest(vault_id="v-pf"), [cand])
    assert exc_info.value.code == "rpc_unavailable"
    assert len(transport.calls) == 0

    # 3. Past close cut-off (current_daa >= expiry - buffer = 164_000)
    probe.fail_with = None
    probe.current_daa = 164_000
    with pytest.raises(RouteError) as exc_info:
        await router.route(RouteRequest(vault_id="v-pf"), [cand])
    assert exc_info.value.code == "past_close_cutoff"
    assert len(transport.calls) == 0

    # 4. Over session cap (first call 50M succeeds, second 50M exceeds 60M session cap)
    probe.current_daa = 100_000
    res = await router.route(RouteRequest(vault_id="v-pf"), [cand])
    assert res.covenant_sequence == 1
    with pytest.raises(RouteError) as exc_info:
        await router.route(RouteRequest(vault_id="v-pf"), [cand])
    assert exc_info.value.code == "over_session_cap"
    assert len(transport.calls) == 1

    # 5. Bool rejected in preflight_vault
    with pytest.raises(CovenantPreflightError) as pf_exc:
        await manager.preflight_vault("v-pf", price_sompi=True, per_call_cap_sompi=100_000_000)
    assert pf_exc.value.code == "bad_type"

    assert manager.metrics().failed_preflight_checks == 5
    assert guard.reserved == {}


@pytest.mark.asyncio
async def test_redteam_forgery_covenant_mismatch_tamper_replay_and_out_of_order() -> None:
    """Reject forged voucher sig, covenant ID mismatch, 1-byte response tamper, replayed and out-of-order seq."""
    probe = StubUtxoProbe(utxo_sompi=200_000_000, current_daa=100_000)
    manager = CovenantVaultManager(probe)
    manager.open_vault(make_open_req(vault_id="v-rt", capacity_sompi=200_000_000))

    body1 = b'{"block":1}'
    sha1 = hashlib.sha256(body1).hexdigest()

    # Forged signature (signed by attacker key)
    forged = sign_streaming_voucher(
        covenant_id=COV_ID_1,
        sequence=1,
        cumulative_settled_sompi=10_000_000,
        response_body=body1,
        secret=ATTACKER_SECRET,
    )
    with pytest.raises(CovenantStateError) as e1:
        await manager.accept_streaming_voucher(
            "v-rt", forged, price_sompi=10_000_000, expected_response_sha256=sha1, per_call_cap_sompi=50_000_000
        )
    assert e1.value.code == "bad_signature"

    # Covenant ID mismatch
    wrong_cov = sign_streaming_voucher(
        covenant_id=COV_ID_2, sequence=1, cumulative_settled_sompi=10_000_000, response_body=body1
    )
    with pytest.raises(CovenantPreflightError) as e2:
        await manager.accept_streaming_voucher(
            "v-rt", wrong_cov, price_sompi=10_000_000, expected_response_sha256=sha1, per_call_cap_sompi=50_000_000
        )
    assert e2.value.code == "covenant_id_mismatch"

    # 1-byte response tamper
    tampered_sha = hashlib.sha256(body1 + b" ").hexdigest()
    good1 = sign_streaming_voucher(
        covenant_id=COV_ID_1, sequence=1, cumulative_settled_sompi=10_000_000, response_body=body1
    )
    with pytest.raises(CovenantStateError) as e3:
        await manager.accept_streaming_voucher(
            "v-rt", good1, price_sompi=10_000_000, expected_response_sha256=tampered_sha, per_call_cap_sompi=50_000_000
        )
    assert e3.value.code == "response_hash_mismatch"

    # Accept valid seq 1
    updated = await manager.accept_streaming_voucher(
        "v-rt", good1, price_sompi=10_000_000, expected_response_sha256=sha1, per_call_cap_sompi=50_000_000
    )
    assert updated.sequence == 1

    # Replay seq 1 -> rejected
    with pytest.raises(CovenantStateError) as e4:
        await manager.accept_streaming_voucher(
            "v-rt", good1, price_sompi=10_000_000, expected_response_sha256=sha1, per_call_cap_sompi=50_000_000
        )
    assert e4.value.code == "replayed_state"

    # Out-of-order seq 3 (skipping seq 2) -> rejected
    skip3 = sign_streaming_voucher(
        covenant_id=COV_ID_1, sequence=3, cumulative_settled_sompi=20_000_000, response_body=body1
    )
    with pytest.raises(CovenantStateError) as e5:
        await manager.accept_streaming_voucher(
            "v-rt", skip3, price_sompi=10_000_000, expected_response_sha256=sha1, per_call_cap_sompi=50_000_000
        )
    assert e5.value.code == "out_of_order_state"


@pytest.mark.asyncio
async def test_concurrent_calls_never_double_count() -> None:
    """20 concurrent attempts with the same sequence/voucher: strictly 1 succeeds, 19 rejected, zero double-count."""
    probe = StubUtxoProbe(utxo_sompi=500_000_000, current_daa=100_000, delay_seconds=0.005)
    manager = CovenantVaultManager(probe)
    manager.open_vault(make_open_req(vault_id="v-race", capacity_sompi=500_000_000))

    body = b'{"concurrent":true}'
    sha = hashlib.sha256(body).hexdigest()
    voucher = sign_streaming_voucher(
        covenant_id=COV_ID_1, sequence=1, cumulative_settled_sompi=10_000_000, response_body=body
    )

    outcomes = await asyncio.gather(
        *[
            manager.accept_streaming_voucher(
                "v-race", voucher, price_sompi=10_000_000, expected_response_sha256=sha, per_call_cap_sompi=50_000_000
            )
            for _ in range(20)
        ],
        return_exceptions=True,
    )
    successes = [o for o in outcomes if not isinstance(o, Exception)]
    failures = [o for o in outcomes if isinstance(o, CovenantStateError)]
    assert len(successes) == 1
    assert len(failures) == 19
    assert all(f.code == "replayed_state" for f in failures)
    v = manager.get_vault("v-race")
    assert v.sequence == 1
    assert v.cumulative_settled_sompi == 10_000_000
    assert manager.metrics().accepted_vouchers == 1


@pytest.mark.asyncio
async def test_batch_close_timeout_refund_min_close_and_close_vs_refund_race() -> None:
    """Verify 0.41 KAS min close, unilateral batch_close, timeout refund, and close-vs-refund race safety."""
    # 0.41 KAS minimum close boundary
    with pytest.raises(CovenantStateError) as e_min:
        covenant_settlement_figures(100_000_000, MIN_VAULT_CLOSE_SOMPI - 1)
    assert e_min.value.code == "below_min_vault_close"
    exact_min = covenant_settlement_figures(100_000_000, MIN_VAULT_CLOSE_SOMPI)
    assert exact_min.settled_sompi == 41_000_000
    assert exact_min.treasury_fee_sompi == 20_000_000
    assert exact_min.seller_sompi == 21_000_000
    assert covenant_fee(2_000_000_000) == 30_000_000  # 1.5% above floor

    # Unilateral seller batch_close after simulated node drop (before close cut-off)
    probe_b = StubUtxoProbe(utxo_sompi=100_000_000, current_daa=150_000)
    mgr_b = CovenantVaultManager(probe_b)
    mgr_b.open_vault(make_open_req(vault_id="v-batch", capacity_sompi=100_000_000, expiry_daa=200_000))
    b_digest = batch_voucher_digest(COV_ID_1, 5, 5, 45_000_000)
    batch_req = BatchCloseRequest(
        sequence=5,
        batch_calls=5,
        settled_sompi=45_000_000,
        buyer_batch_sig=sign_schnorr(b_digest, BUYER_SECRET).hex(),
        seller_sig=sign_schnorr(b_digest, SELLER_SECRET).hex(),
    )
    # Past cut-off must fail
    probe_b.current_daa = 164_000
    with pytest.raises(CovenantStateError) as e_cut:
        await mgr_b.batch_close("v-batch", batch_req)
    assert e_cut.value.code == "past_close_cutoff"

    # Before cut-off succeeds
    probe_b.current_daa = 150_000
    res_b = await mgr_b.batch_close("v-batch", batch_req)
    assert res_b.close_path == "batch_close"
    assert res_b.status == "closed_batch"
    assert mgr_b.metrics().batch_closes == 1

    # Timeout refund
    probe_r = StubUtxoProbe(utxo_sompi=100_000_000, current_daa=199_999)
    mgr_r = CovenantVaultManager(probe_r)
    mgr_r.open_vault(make_open_req(vault_id="v-ref", capacity_sompi=100_000_000, expiry_daa=200_000))
    r_digest = refund_digest(COV_ID_1, 98_000_000)
    r_req = RefundRequest(buyer_sig=sign_schnorr(r_digest, BUYER_SECRET).hex())
    with pytest.raises(CovenantStateError) as e_early:
        await mgr_r.refund("v-ref", r_req)
    assert e_early.value.code == "vault_not_expired"

    probe_r.current_daa = 200_000
    res_r = await mgr_r.refund("v-ref", r_req)
    assert res_r.close_path == "refund"
    assert res_r.buyer_change_sompi == 98_000_000
    assert mgr_r.metrics().refunds == 1

    # Close-vs-refund race under concurrency: strictly 1 winner
    probe_race = StubUtxoProbe(utxo_sompi=100_000_000, current_daa=200_000, delay_seconds=0.005)
    mgr_race = CovenantVaultManager(probe_race)
    mgr_race.open_vault(make_open_req(vault_id="v-cvr", capacity_sompi=100_000_000, expiry_daa=200_000))
    c_digest = coop_close_digest(COV_ID_1, 0, 50_000_000)
    coop_req = CoopCloseRequest(
        final_sequence=0,
        settled_sompi=50_000_000,
        buyer_sig=sign_schnorr(c_digest, BUYER_SECRET).hex(),
        seller_sig=sign_schnorr(c_digest, SELLER_SECRET).hex(),
    )
    race_results = await asyncio.gather(
        mgr_race.coop_close("v-cvr", coop_req),
        mgr_race.refund("v-cvr", r_req),
        return_exceptions=True,
    )
    winners = [r for r in race_results if not isinstance(r, Exception)]
    losers = [r for r in race_results if isinstance(r, CovenantStateError)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert losers[0].code == "vault_not_open"
    assert mgr_race.metrics().open_vaults == 0


@pytest.mark.asyncio
async def test_transferable_compute_voucher_scoped_agent_key_and_redteam() -> None:
    """Transferable compute voucher tied to scoped agent key: valid redemption, replay/scope/expiry/sig rejection."""
    probe = StubUtxoProbe(utxo_sompi=50_000_000, current_daa=100_000, covenant_id=COV_ID_2)
    manager = CovenantVaultManager(probe)
    scope_sha = hashlib.sha256(b"https://relay-1.example.test/v1/infer").hexdigest()
    wrong_scope_sha = hashlib.sha256(b"https://other.example.test/v1/infer").hexdigest()
    body = b'{"tokens":128}'
    resp_sha = hashlib.sha256(body).hexdigest()

    del_digest = compute_delegation_digest(COV_ID_2, AGENT_PUBKEY, 25_000_000, 200_000, scope_sha)
    delegation = ComputeVoucherDelegation(
        covenant_id=COV_ID_2,
        utxo_txid=UTXO_TXID,
        utxo_vout=1,
        holder_pubkey=BUYER_PUBKEY,
        agent_pubkey=AGENT_PUBKEY,
        max_amount_sompi=25_000_000,
        expiry_daa=200_000,
        scope_sha256=scope_sha,
        holder_sig=sign_schnorr(del_digest, BUYER_SECRET).hex(),
    )
    red_digest = compute_voucher_digest(COV_ID_2, AGENT_PUBKEY, SELLER_PUBKEY, 10_000_000, 200_000, resp_sha)
    proof = ComputeVoucherProof(
        delegation=delegation,
        seller_pubkey=SELLER_PUBKEY,
        amount_sompi=10_000_000,
        response_sha256=resp_sha,
        agent_sig=sign_schnorr(red_digest, AGENT_SECRET).hex(),
    )

    # Wrong scope rejected
    with pytest.raises(CovenantPreflightError) as e_scope:
        await manager.redeem_compute_voucher(
            proof,
            expected_response_sha256=resp_sha,
            expected_scope_sha256=wrong_scope_sha,
            per_call_cap_sompi=50_000_000,
        )
    assert e_scope.value.code == "scope_mismatch"

    # Forged agent sig rejected
    forged_proof = proof.model_copy(update={"agent_sig": sign_schnorr(red_digest, ATTACKER_SECRET).hex()})
    with pytest.raises(CovenantStateError) as e_sig:
        await manager.redeem_compute_voucher(
            forged_proof,
            expected_response_sha256=resp_sha,
            expected_scope_sha256=scope_sha,
            per_call_cap_sompi=50_000_000,
        )
    assert e_sig.value.code == "bad_signature"

    # Valid redemption succeeds once
    figs = await manager.redeem_compute_voucher(
        proof, expected_response_sha256=resp_sha, expected_scope_sha256=scope_sha, per_call_cap_sompi=50_000_000
    )
    assert figs.settled_sompi == 10_000_000

    # Single-spend replay rejected
    with pytest.raises(CovenantStateError) as e_rep:
        await manager.redeem_compute_voucher(
            proof, expected_response_sha256=resp_sha, expected_scope_sha256=scope_sha, per_call_cap_sompi=50_000_000
        )
    assert e_rep.value.code == "voucher_already_redeemed"


def test_open_vault_validation_rejects_bad_inputs() -> None:
    probe = StubUtxoProbe()
    mgr = CovenantVaultManager(probe)

    with pytest.raises(CovenantError) as e_min:
        mgr.open_vault(make_open_req(vault_id="v-small", capacity_sompi=MIN_VAULT_CLOSE_SOMPI - 1))
    assert e_min.value.code == "below_min_vault_close"

    with pytest.raises(CovenantError) as e_net:
        mgr.open_vault(VaultOpenRequest(**{**make_open_req(vault_id="v-net").model_dump(), "network": "kaspa:mainnet"}))
    assert e_net.value.code == "wrong_network"

    with pytest.raises(ValueError, match="non-zero"):
        make_open_req(vault_id="v-zero", covenant_id=ZERO_COVENANT_ID)

    assert COVENANT_NETWORK == "kaspa:testnet-10"


# --------------------------------------------------------------------------------------------------------------------
# Round 2 regressions
# --------------------------------------------------------------------------------------------------------------------

UTXO_TXID_2 = "ee" * 32


@pytest.mark.asyncio
async def test_r2_high1_duplicate_covenant_id_or_utxo_alias_rejected() -> None:
    """A second vault_id aliasing the same covenant_id or funding outpoint is refused (no seq reset replay)."""
    probe = StubUtxoProbe(utxo_sompi=200_000_000, current_daa=100_000)
    manager = CovenantVaultManager(probe)
    manager.open_vault(make_open_req(vault_id="alias-a", capacity_sompi=200_000_000))
    body = b'{"alias":1}'
    sha = hashlib.sha256(body).hexdigest()
    seq1 = sign_streaming_voucher(
        covenant_id=COV_ID_1, sequence=1, cumulative_settled_sompi=10_000_000, response_body=body
    )
    await manager.accept_streaming_voucher(
        "alias-a", seq1, price_sompi=10_000_000, expected_response_sha256=sha, per_call_cap_sompi=50_000_000
    )

    # Same covenant_id, same outpoint, new vault_id
    with pytest.raises(CovenantStateError) as e1:
        manager.open_vault(make_open_req(vault_id="alias-b", capacity_sompi=200_000_000))
    assert e1.value.code == "duplicate_covenant_id"

    # Same covenant_id, different outpoint
    with pytest.raises(CovenantStateError) as e2:
        manager.open_vault(
            VaultOpenRequest(**{**make_open_req(vault_id="alias-c").model_dump(), "utxo_txid": UTXO_TXID_2})
        )
    assert e2.value.code == "duplicate_covenant_id"

    # Different covenant_id, same outpoint (utxo_txid, utxo_vout)
    with pytest.raises(CovenantStateError) as e3:
        manager.open_vault(make_open_req(vault_id="alias-d", covenant_id=COV_ID_2))
    assert e3.value.code == "duplicate_vault_utxo"

    # Same txid but different vout and different covenant_id is a distinct outpoint: allowed
    ok = manager.open_vault(
        VaultOpenRequest(**{**make_open_req(vault_id="alias-e", covenant_id=COV_ID_2).model_dump(), "utxo_vout": 1})
    )
    assert ok.sequence == 0

    # The alias never exists, so the seq=1 voucher cannot be replayed through it
    with pytest.raises(CovenantStateError) as e4:
        manager.get_vault("alias-b")
    assert e4.value.code == "vault_not_found"
    with pytest.raises(CovenantStateError) as e5:
        await manager.accept_streaming_voucher(
            "alias-a", seq1, price_sompi=10_000_000, expected_response_sha256=sha, per_call_cap_sompi=50_000_000
        )
    assert e5.value.code == "replayed_state"

    # Finalized vaults keep their claim: closing alias-a does not free its covenant_id / outpoint
    digest = coop_close_digest(COV_ID_1, 1, 41_000_000)
    await manager.coop_close(
        "alias-a",
        CoopCloseRequest(
            final_sequence=1,
            settled_sompi=41_000_000,
            buyer_sig=sign_schnorr(digest, BUYER_SECRET).hex(),
            seller_sig=sign_schnorr(digest, SELLER_SECRET).hex(),
        ),
    )
    with pytest.raises(CovenantStateError) as e6:
        manager.open_vault(make_open_req(vault_id="alias-f"))
    assert e6.value.code == "duplicate_covenant_id"
    assert manager.metrics().open_vaults == 1


def _coop_req(final_sequence: int = 0, settled: int = 50_000_000) -> CoopCloseRequest:
    digest = coop_close_digest(COV_ID_1, final_sequence, settled)
    return CoopCloseRequest(
        final_sequence=final_sequence,
        settled_sompi=settled,
        buyer_sig=sign_schnorr(digest, BUYER_SECRET).hex(),
        seller_sig=sign_schnorr(digest, SELLER_SECRET).hex(),
    )


@pytest.mark.asyncio
async def test_r2_medium1_coop_close_probes_l1_fail_closed() -> None:
    """coop_close rejects a spent UTXO, a mismatched on-chain covenant_id, and RPC errors; vault stays open."""
    probe = StubUtxoProbe(utxo_sompi=100_000_000, current_daa=100_000)
    mgr = CovenantVaultManager(probe)
    mgr.open_vault(make_open_req(vault_id="coop-probe", capacity_sompi=100_000_000))

    probe.unspent = False
    with pytest.raises(CovenantStateError) as e1:
        await mgr.coop_close("coop-probe", _coop_req())
    assert e1.value.code == "vault_utxo_spent"

    probe.unspent = True
    probe.covenant_id = COV_ID_2
    with pytest.raises(CovenantStateError) as e2:
        await mgr.coop_close("coop-probe", _coop_req())
    assert e2.value.code == "covenant_id_mismatch"

    probe.covenant_id = COV_ID_1
    probe.fail_with = RuntimeError("kaspad timeout")
    with pytest.raises(CovenantPreflightError) as e3:
        await mgr.coop_close("coop-probe", _coop_req())
    assert e3.value.code == "rpc_unavailable"
    probe.fail_with = None

    assert mgr.get_vault("coop-probe").status == "open"
    assert mgr.metrics().cooperative_closes == 0
    res = await mgr.coop_close("coop-probe", _coop_req())
    assert res.status == "closed_coop"


def _compute_proof(scope_sha: str, body: bytes) -> ComputeVoucherProof:
    resp_sha = hashlib.sha256(body).hexdigest()
    del_digest = compute_delegation_digest(COV_ID_2, AGENT_PUBKEY, 25_000_000, 200_000, scope_sha)
    delegation = ComputeVoucherDelegation(
        covenant_id=COV_ID_2,
        utxo_txid=UTXO_TXID,
        utxo_vout=1,
        holder_pubkey=BUYER_PUBKEY,
        agent_pubkey=AGENT_PUBKEY,
        max_amount_sompi=25_000_000,
        expiry_daa=200_000,
        scope_sha256=scope_sha,
        holder_sig=sign_schnorr(del_digest, BUYER_SECRET).hex(),
    )
    red_digest = compute_voucher_digest(COV_ID_2, AGENT_PUBKEY, SELLER_PUBKEY, 10_000_000, 200_000, resp_sha)
    return ComputeVoucherProof(
        delegation=delegation,
        seller_pubkey=SELLER_PUBKEY,
        amount_sompi=10_000_000,
        response_sha256=resp_sha,
        agent_sig=sign_schnorr(red_digest, AGENT_SECRET).hex(),
    )


@dataclass
class ComputeVoucherTransport:
    body: bytes
    proof: ComputeVoucherProof
    reported_scope: str | None

    async def send(
        self, candidate: Candidate, mode: PaymentMode, amount_sompi: int, request: RouteRequest
    ) -> TransportResponse:
        return TransportResponse(
            status_code=200,
            body=self.body,
            content_type="application/json",
            compute_voucher=self.proof,
            compute_scope_sha256=self.reported_scope,
        )


@pytest.mark.asyncio
async def test_r2_nit1_compute_scope_derived_from_request_not_transport() -> None:
    provider = "https://relay-scope.example.test"
    path = "v1/infer"
    request_scope = hashlib.sha256(f"{provider}/{path}".encode()).hexdigest()
    other_scope = hashlib.sha256(b"https://attacker.example.test/v1/infer").hexdigest()
    body = b'{"tokens":8}'
    cand = Candidate(
        provider_url=provider,
        kind="kasrelay_node",
        healthy=True,
        price_sompi=10_000_000,
        latency_ms=5.0,
        covenant_compute_voucher_available=True,
        on_chain_available=False,
    )

    # Transport claims the voucher's own (different) scope: router must still check the request-derived scope
    probe = StubUtxoProbe(utxo_sompi=50_000_000, current_daa=100_000, covenant_id=COV_ID_2)
    mgr = CovenantVaultManager(probe)
    guard = MemorySpendGuard()
    router = SmartRouter(
        guard,
        ComputeVoucherTransport(body=body, proof=_compute_proof(other_scope, body), reported_scope=other_scope),
        max_spend_per_call_sompi=50_000_000,
        covenant_manager=mgr,
    )
    with pytest.raises(RouteError) as e1:
        await router.route(RouteRequest(path=path), [cand])
    assert e1.value.code == "scope_mismatch"
    assert guard.reserved == {}

    # Voucher bound to the request scope succeeds even if the transport reports nothing
    mgr2 = CovenantVaultManager(StubUtxoProbe(utxo_sompi=50_000_000, current_daa=100_000, covenant_id=COV_ID_2))
    router2 = SmartRouter(
        MemorySpendGuard(),
        ComputeVoucherTransport(body=body, proof=_compute_proof(request_scope, body), reported_scope=None),
        max_spend_per_call_sompi=50_000_000,
        covenant_manager=mgr2,
    )
    res = await router2.route(RouteRequest(path=path), [cand])
    assert res.payment_mode == "covenant_compute_voucher"
    assert res.covenant_vault_id == COV_ID_2
