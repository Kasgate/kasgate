"""Testnet 10 kUSDT (KCC-20) Pay checkout rail, v2 receipt kusdt_settlement binding, and multi-asset ledger."""

from __future__ import annotations

import dataclasses
import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from app import pay_checkout as pay_checkout_module
from app.config import Settings
from app.ledger import (
    ASSET_KAS,
    ASSET_KUSDT,
    MultiAssetLedgerEntry,
    MultiAssetLedgerError,
    format_asset_units,
    parse_asset_units,
    summarize_multi_asset_entries,
    validate_ledger_asset_network,
)
from app.pay_addresses import SettlementAddressError, validate_settlement_address
from app.pay_checkout import (
    PaySession,
    get_kusdt_verifier,
    get_pay_network,
    get_payout_routers,
    kusdt_output_lock_key,
    session_key,
    txid_lock_key,
    usd_to_kusdt_units,
)
from app.pay_router import (
    DIRECT_KUSDT_ROUTER,
    DirectKusdtPayoutRouter,
    SettlementEvidence,
    UnsupportedRailError,
    default_routers,
)
from app.proxy import lock_key as shared_tx_lock_key
from app.receipts import (
    KusdtSettlementBlock,
    ReceiptVerificationError,
    verify_receipt,
)
from app.settlement_verifier.kusdt_l1 import (
    KUSDT_DECIMALS,
    MAINNET_KUSDT_COVENANT_ID,
    TN10_KUSDT_COVENANT_ID,
    KusdtTransferProof,
)
from tests.conftest import MERCHANT_ADDRESS, Seed, SettingsOverride, bearer
from tests.fixtures.receipt_test_key import TEST_RECEIPT_PUBKEY_HEX
from tests.test_pay_checkout import MAINNET_ADDRESS, PayHarness, session_body

pytest_plugins = ["tests.test_pay_checkout"]


def _tx(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


@dataclass
class FakeKusdtVerifier:
    proof_by_txid: dict[str, KusdtTransferProof]
    calls: list[dict[str, Any]]

    async def verify(
        self,
        *,
        txid: object,
        merchant_address: object,
        expected_amount_units: object,
        min_daa_depth: int | None = None,
        network: object | None = None,
        covenant_id: str | None = None,
    ) -> KusdtTransferProof:
        self.calls.append(
            {
                "txid": txid,
                "merchant_address": merchant_address,
                "expected_amount_units": expected_amount_units,
                "min_daa_depth": min_daa_depth,
                "network": network,
                "covenant_id": covenant_id,
            }
        )
        key = str(txid).lower()
        if key in self.proof_by_txid:
            return self.proof_by_txid[key]
        return KusdtTransferProof(
            verified=False,
            failure_reason="tx_not_found",
            txid=key,
            network="kaspa:testnet-10",
            merchant_address=str(merchant_address),
            expected_amount_units=int(expected_amount_units) if isinstance(expected_amount_units, int) else 0,
            covenant_id=TN10_KUSDT_COVENANT_ID,
            decimals=KUSDT_DECIMALS,
        )


def _ok_proof(txid: str, merchant_address: str, units: int, output_index: int = 0) -> KusdtTransferProof:
    return KusdtTransferProof(
        verified=True,
        txid=txid,
        merchant_address=merchant_address,
        expected_amount_units=units,
        matched_amount_units=units,
        output_index=output_index,
        matched_output_indices=(output_index,),
        covenant_id=TN10_KUSDT_COVENANT_ID,
        decimals=KUSDT_DECIMALS,
        network="kaspa:testnet-10",
        accepting_block_hash="a" * 64,
        accepting_block_daa_score=1_000_000,
        current_daa_score=1_000_020,
        daa_depth=20,
    )


def test_usd_to_kusdt_units_exact_integer_math() -> None:
    assert usd_to_kusdt_units(Decimal("1.00")) == 1_000_000
    assert usd_to_kusdt_units(Decimal("1.99")) == 1_990_000
    assert usd_to_kusdt_units(Decimal("25.50")) == 25_500_000
    assert usd_to_kusdt_units(Decimal("0.01")) == 10_000


def test_kusdt_config_min_daa_depth_validation() -> None:
    base = {
        "kasgate_treasury_address": MERCHANT_ADDRESS,
        "encryption_key": "A" * 44,
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "redis_url": "redis://localhost:6379/0",
    }
    s_default = Settings(**base)
    assert s_default.kusdt_tn10_min_daa_depth == 10
    s_custom = Settings(**base, kusdt_tn10_min_daa_depth=300)
    assert s_custom.kusdt_tn10_min_daa_depth == 300
    with pytest.raises(ValidationError):
        Settings(**base, kusdt_tn10_min_daa_depth=0)


def test_validate_settlement_address_kusdt_tn10_only() -> None:
    target = validate_settlement_address("KUSDT", "kaspa", MERCHANT_ADDRESS, network="kaspa:testnet-10")
    assert target.asset == "KUSDT"
    assert target.chain == "kaspa"
    assert target.address == MERCHANT_ADDRESS

    with pytest.raises(SettlementAddressError) as exc_info:
        validate_settlement_address("KUSDT", "kaspa", MAINNET_ADDRESS, network="kaspa:mainnet")
    assert exc_info.value.code == "unsupported_rail"

    with pytest.raises(SettlementAddressError):
        validate_settlement_address("KUSDT", "kaspa", MAINNET_ADDRESS, network="kaspa:testnet-10")


@pytest.mark.asyncio
async def test_direct_kusdt_router_fails_closed_on_mainnet() -> None:
    router = DirectKusdtPayoutRouter()
    ev = SettlementEvidence(
        session_id="pay_" + "1" * 32,
        network="kaspa:mainnet",
        settlement_asset="KUSDT",
        settlement_chain="kaspa",
        settlement_address=MAINNET_ADDRESS,
        amount_usd=Decimal("2.00"),
        quoted_sompi=1_000_000,
        txid=_tx("mainnet-ev"),
        simulated_ref=None,
        amount_token_units=2_000_000,
        covenant_id=TN10_KUSDT_COVENANT_ID,
        token_decimals=6,
    )
    with pytest.raises(UnsupportedRailError):
        await router.execute(ev)


@pytest.mark.asyncio
async def test_kusdt_tn10_create_confirm_receipt_and_replay_protection(
    pay: PayHarness,
    seeded: Seed,
    override_settings: SettingsOverride,
) -> None:
    override_settings(kusdt_tn10_min_daa_depth=12)
    txid = _tx("kusdt-valid-settlement-1")
    fake = FakeKusdtVerifier(
        proof_by_txid={txid: _ok_proof(txid, MERCHANT_ADDRESS, 1_990_000, output_index=1)},
        calls=[],
    )
    pay.app.dependency_overrides[get_kusdt_verifier] = lambda: fake
    pay.app.dependency_overrides[get_payout_routers] = default_routers

    create_resp = await pay.client.post(
        "/v1/pay/sessions",
        headers=bearer(seeded.api_key),
        json=session_body(
            merchant_id=str(seeded.merchant_id),
            amount_usd="1.99",
            settlement_asset="KUSDT",
            settlement_chain="kaspa",
            settlement_address=MERCHANT_ADDRESS,
            demo=False,
        ),
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    assert created["rail"] == "kusdt:kaspa"
    assert created["covenant_id"] == TN10_KUSDT_COVENANT_ID
    assert created["token_decimals"] == 6
    assert created["amount_token_units"] == 1_990_000
    assert created["deposit_address"] == MERCHANT_ADDRESS
    assert created["settlement_address"] == MERCHANT_ADDRESS

    confirm_resp = await pay.client.post(
        f"/v1/pay/sessions/{created['session_id']}/confirm",
        json={"txid": txid},
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    settled = confirm_resp.json()
    assert settled["status"] == "settled"
    assert settled["payout"]["router"] == DIRECT_KUSDT_ROUTER
    assert settled["payout"]["mode"] == "direct_kusdt"
    assert settled["payout"]["payout_amount_token_units"] == 1_990_000
    assert settled["payout"]["covenant_id"] == TN10_KUSDT_COVENANT_ID
    assert settled["payout"]["token_decimals"] == 6
    assert fake.calls[0]["min_daa_depth"] == 12
    assert fake.calls[0]["expected_amount_units"] == 1_990_000

    receipt = settled["receipt"]
    assert receipt["scheme"] == "kasgate-receipt-v2"
    assert receipt["network"] == "kaspa:testnet-10"
    assert receipt["kusdt_settlement"] == {
        "covenant_id": TN10_KUSDT_COVENANT_ID,
        "amount_units": 1_990_000,
        "decimals": 6,
        "output_index": 1,
        "txid": txid,
        "network": "kaspa:testnet-10",
    }
    verify_receipt(receipt, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network="kaspa:testnet-10")

    for field, tampered_val in (
        ("covenant_id", "b" * 64),
        ("amount_units", 1_990_001),
        ("output_index", 2),
        ("txid", _tx("other-tx")),
    ):
        bad = dict(receipt)
        bad["kusdt_settlement"] = {**receipt["kusdt_settlement"], field: tampered_val}
        with pytest.raises(ReceiptVerificationError):
            verify_receipt(bad, pubkeys=TEST_RECEIPT_PUBKEY_HEX, network="kaspa:testnet-10")

    create_resp2 = await pay.client.post(
        "/v1/pay/sessions",
        headers=bearer(seeded.api_key),
        json=session_body(
            merchant_id=str(seeded.merchant_id),
            amount_usd="1.99",
            settlement_asset="KUSDT",
            settlement_chain="kaspa",
            settlement_address=MERCHANT_ADDRESS,
            demo=False,
        ),
    )
    assert create_resp2.status_code == 201
    sid2 = create_resp2.json()["session_id"]

    replay_resp = await pay.client.post(
        f"/v1/pay/sessions/{sid2}/confirm",
        json={"txid": txid},
    )
    assert replay_resp.status_code == 409
    assert replay_resp.json()["error"] == "txid_already_used"

    # Even if Redis txid locks are cleared, Postgres PayOrder.kas_tx_id check still blocks replay.
    await pay.redis.delete(txid_lock_key(txid))
    await pay.redis.delete(f"kasgate:tx:{txid}")
    await pay.redis.delete(f"kasgate:receipt:{txid}")
    replay_after_flush = await pay.client.post(
        f"/v1/pay/sessions/{sid2}/confirm",
        json={"txid": txid},
    )
    assert replay_after_flush.status_code == 409
    assert replay_after_flush.json()["error"] == "txid_already_used"


@pytest.mark.asyncio
async def test_kusdt_mainnet_fails_closed_422_on_create_config_confirm_refresh(
    pay: PayHarness,
) -> None:
    pay.app.dependency_overrides[get_pay_network] = lambda: "kaspa:mainnet"
    cfg = (await pay.client.get("/v1/pay/config")).json()
    assert "kusdt:kaspa" not in cfg["supported_rails"]

    resp_create = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(
            settlement_asset="KUSDT",
            settlement_chain="kaspa",
            settlement_address=MAINNET_ADDRESS,
            demo=False,
        ),
    )
    assert resp_create.status_code == 422
    assert resp_create.json()["error"] == "unsupported_rail"

    pay.app.dependency_overrides[get_pay_network] = lambda: "kaspa:testnet-10"
    resp_mainnet_cov = await pay.client.post(
        "/v1/pay/sessions",
        json={
            **session_body(
                settlement_asset="KUSDT",
                settlement_chain="kaspa",
                settlement_address=MERCHANT_ADDRESS,
                demo=False,
            ),
            "covenant_id": MAINNET_KUSDT_COVENANT_ID,
        },
    )
    assert resp_mainnet_cov.status_code == 422
    assert resp_mainnet_cov.json()["error"] == "unsupported_rail"

    created = (
        await pay.client.post(
            "/v1/pay/sessions",
            json=session_body(
                settlement_asset="KUSDT",
                settlement_chain="kaspa",
                settlement_address=MERCHANT_ADDRESS,
                demo=False,
            ),
        )
    ).json()
    sid = created["session_id"]

    pay.app.dependency_overrides[get_pay_network] = lambda: "kaspa:mainnet"
    resp_confirm = await pay.client.post(
        f"/v1/pay/sessions/{sid}/confirm",
        json={"txid": _tx("mainnet-confirm-attempt")},
    )
    assert resp_confirm.status_code == 422
    assert resp_confirm.json()["error"] == "unsupported_rail"

    resp_refresh = await pay.client.post(f"/v1/pay/sessions/{sid}/refresh")
    assert resp_refresh.status_code == 422
    assert resp_refresh.json()["error"] == "unsupported_rail"


@pytest.mark.asyncio
async def test_kusdt_verifier_error_mapping_and_lock_release(pay: PayHarness) -> None:
    tx_unconf = _tx("kusdt-unconfirmed")
    tx_under = _tx("kusdt-underpaid")
    tx_rpc = _tx("kusdt-rpc-err")
    fake = FakeKusdtVerifier(
        proof_by_txid={
            tx_unconf: KusdtTransferProof(
                verified=False,
                failure_reason="insufficient_daa_depth",
                txid=tx_unconf,
                network="kaspa:testnet-10",
                covenant_id=TN10_KUSDT_COVENANT_ID,
                merchant_address=MERCHANT_ADDRESS,
                expected_amount_units=1_000_000,
            ),
            tx_under: KusdtTransferProof(
                verified=False,
                failure_reason="insufficient_amount",
                txid=tx_under,
                network="kaspa:testnet-10",
                covenant_id=TN10_KUSDT_COVENANT_ID,
                merchant_address=MERCHANT_ADDRESS,
                expected_amount_units=1_000_000,
                matched_amount_units=500_000,
            ),
            tx_rpc: KusdtTransferProof(
                verified=False,
                failure_reason="rpc_unavailable",
                txid=tx_rpc,
                network="kaspa:testnet-10",
                covenant_id=TN10_KUSDT_COVENANT_ID,
                merchant_address=MERCHANT_ADDRESS,
                expected_amount_units=1_000_000,
            ),
        },
        calls=[],
    )
    pay.app.dependency_overrides[get_kusdt_verifier] = lambda: fake
    pay.app.dependency_overrides[get_payout_routers] = default_routers
    sid = (
        await pay.client.post(
            "/v1/pay/sessions",
            json=session_body(
                amount_usd="1.00",
                settlement_asset="KUSDT",
                settlement_chain="kaspa",
                settlement_address=MERCHANT_ADDRESS,
                demo=False,
            ),
        )
    ).json()["session_id"]

    r1 = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": tx_unconf})
    assert r1.status_code == 402 and r1.json()["error"] == "l1_unconfirmed"

    r2 = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": tx_under})
    assert r2.status_code == 402 and r2.json()["error"] == "l1_underpaid"

    r3 = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": tx_rpc})
    assert r3.status_code == 503 and r3.json()["error"] == "rpc_unavailable"

    fake.proof_by_txid[tx_rpc] = _ok_proof(tx_rpc, MERCHANT_ADDRESS, 1_000_000)
    r4 = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": tx_rpc})
    assert r4.status_code == 200 and r4.json()["status"] == "settled"


def test_multi_asset_gateway_ledger() -> None:
    assert validate_ledger_asset_network("KAS", "kaspa:mainnet") == ASSET_KAS
    assert validate_ledger_asset_network("KUSDT", "kaspa:testnet-10") == ASSET_KUSDT
    with pytest.raises(MultiAssetLedgerError) as exc:
        validate_ledger_asset_network("KUSDT", "kaspa:mainnet")
    assert exc.value.code == "unsupported_rail"

    assert parse_asset_units("KUSDT", "1.999550") == 1_999_550
    assert format_asset_units("KUSDT", 1_999_550) == "1.999550"
    assert parse_asset_units("KAS", "2.5") == 250_000_000
    assert format_asset_units("KAS", 250_000_000) == "2.50000000"

    with pytest.raises(MultiAssetLedgerError):
        parse_asset_units("KUSDT", "1.1234567")
    with pytest.raises(MultiAssetLedgerError):
        MultiAssetLedgerEntry(asset="KUSDT", direction="credit", amount_units=True, network="kaspa:testnet-10")  # type: ignore[arg-type]

    entries = [
        MultiAssetLedgerEntry(asset="KAS", direction="credit", amount_units=100_000_000, network="kaspa:testnet-10"),
        MultiAssetLedgerEntry(asset="KAS", direction="debit", amount_units=25_000_000, network="kaspa:testnet-10"),
        MultiAssetLedgerEntry(asset="KUSDT", direction="credit", amount_units=5_000_000, network="kaspa:testnet-10"),
        MultiAssetLedgerEntry(asset="KUSDT", direction="debit", amount_units=1_250_000, network="kaspa:testnet-10"),
    ]
    summary = summarize_multi_asset_entries(entries)
    assert summary.kas_net_sompi == 75_000_000
    assert summary.kusdt_net_units == 3_750_000


def test_kusdt_settlement_block_rejects_mainnet_covenant() -> None:
    with pytest.raises(ValidationError):
        KusdtSettlementBlock.model_validate(
            {
                "covenant_id": MAINNET_KUSDT_COVENANT_ID,
                "amount_units": 1_000_000,
                "decimals": 6,
                "output_index": 0,
                "txid": _tx("bad-cov"),
                "network": "kaspa:testnet-10",
            }
        )


# ---------------------------------------------------------------- Round 2: payment age + lock release on errors


async def _assert_kusdt_locks_free(pay: PayHarness, txid: str, output_index: int = 0) -> None:
    assert await pay.redis.get(txid_lock_key(txid)) is None
    assert await pay.redis.get(shared_tx_lock_key(txid)) is None
    assert await pay.redis.get(kusdt_output_lock_key(txid, output_index)) is None


async def _create_kusdt_session(pay: PayHarness) -> str:
    resp = await pay.client.post(
        "/v1/pay/sessions",
        json=session_body(
            amount_usd="1.00",
            settlement_asset="KUSDT",
            settlement_chain="kaspa",
            settlement_address=MERCHANT_ADDRESS,
            demo=False,
        ),
    )
    assert resp.status_code == 201, resp.text
    session_id: str = resp.json()["session_id"]
    return session_id


async def _set_session_created_at_daa(pay: PayHarness, session_id: str, value: int | None) -> None:
    key = session_key(session_id)
    stored = PaySession.model_validate_json(await pay.redis.get(key)).model_copy(update={"created_at_daa": value})
    await pay.redis.set(key, stored.model_dump_json(), ex=900)


def _use_fake(pay: PayHarness, fake: FakeKusdtVerifier) -> None:
    pay.app.dependency_overrides[get_kusdt_verifier] = lambda: fake
    pay.app.dependency_overrides[get_payout_routers] = default_routers


async def test_kusdt_historical_tx_predating_session_rejected_and_locks_released(pay: PayHarness) -> None:
    sid = await _create_kusdt_session(pay)
    await _set_session_created_at_daa(pay, sid, 500_000)
    txid = _tx("kusdt-historical-tx")
    proof = dataclasses.replace(_ok_proof(txid, MERCHANT_ADDRESS, 1_000_000), accepting_block_daa_score=100_000)
    _use_fake(pay, FakeKusdtVerifier(proof_by_txid={txid: proof}, calls=[]))

    resp = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    assert (resp.status_code, resp.json()["error"]) == (402, "l1_tx_predates_session")
    await _assert_kusdt_locks_free(pay, txid)
    assert (await pay.client.get(f"/v1/pay/sessions/{sid}")).json()["status"] != "settled"

    # The rejected txid is not burned: a fresh payment accepted at the session DAA settles it.
    fresh = _tx("kusdt-fresh-after-historical")
    fake = FakeKusdtVerifier(
        proof_by_txid={
            fresh: dataclasses.replace(_ok_proof(fresh, MERCHANT_ADDRESS, 1_000_000), accepting_block_daa_score=500_000)
        },
        calls=[],
    )
    _use_fake(pay, fake)
    ok = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": fresh})
    assert ok.status_code == 200 and ok.json()["status"] == "settled"


async def test_kusdt_confirm_without_session_daa_fails_closed(pay: PayHarness) -> None:
    sid = await _create_kusdt_session(pay)
    await _set_session_created_at_daa(pay, sid, None)
    txid = _tx("kusdt-no-session-daa")
    fake = FakeKusdtVerifier(proof_by_txid={txid: _ok_proof(txid, MERCHANT_ADDRESS, 1_000_000)}, calls=[])
    _use_fake(pay, fake)

    resp = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    assert (resp.status_code, resp.json()["error"]) == (503, "rpc_unavailable")
    assert fake.calls == []
    await _assert_kusdt_locks_free(pay, txid)


async def test_kusdt_proof_without_accepting_daa_fails_closed(pay: PayHarness) -> None:
    sid = await _create_kusdt_session(pay)
    txid = _tx("kusdt-no-proof-daa")
    proof = dataclasses.replace(_ok_proof(txid, MERCHANT_ADDRESS, 1_000_000), accepting_block_daa_score=None)
    _use_fake(pay, FakeKusdtVerifier(proof_by_txid={txid: proof}, calls=[]))

    resp = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    assert (resp.status_code, resp.json()["error"]) == (402, "l1_daa_score_missing")
    await _assert_kusdt_locks_free(pay, txid)


async def test_kusdt_payment_accepted_at_session_daa_boundary_settles(pay: PayHarness) -> None:
    sid = await _create_kusdt_session(pay)
    stored = PaySession.model_validate_json(await pay.redis.get(session_key(sid)))
    assert stored.created_at_daa is not None
    txid = _tx("kusdt-boundary-daa")
    proof = dataclasses.replace(
        _ok_proof(txid, MERCHANT_ADDRESS, 1_000_000), accepting_block_daa_score=stored.created_at_daa
    )
    _use_fake(pay, FakeKusdtVerifier(proof_by_txid={txid: proof}, calls=[]))

    resp = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "settled"
    assert await pay.redis.get(txid_lock_key(txid)) is not None


@dataclass
class RaisingKusdtVerifier(FakeKusdtVerifier):
    error: BaseException | None = None

    async def verify(self, **kwargs: Any) -> KusdtTransferProof:
        if self.error is not None:
            raise self.error
        return await super().verify(**kwargs)


async def test_kusdt_unexpected_verifier_exception_releases_txid_lock(pay: PayHarness) -> None:
    sid = await _create_kusdt_session(pay)
    txid = _tx("kusdt-verifier-runtime-error")
    fake = RaisingKusdtVerifier(proof_by_txid={}, calls=[], error=RuntimeError("unexpected verifier crash"))
    _use_fake(pay, fake)

    with pytest.raises(RuntimeError, match="unexpected verifier crash"):
        await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    await _assert_kusdt_locks_free(pay, txid)

    # The txid was not burned by the crash: once the verifier recovers, the same txid settles.
    fake.error = None
    fake.proof_by_txid[txid] = _ok_proof(txid, MERCHANT_ADDRESS, 1_000_000)
    ok = await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    assert ok.status_code == 200 and ok.json()["status"] == "settled"


async def test_kusdt_unexpected_output_claim_exception_releases_both_locks(
    pay: PayHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await _create_kusdt_session(pay)
    txid = _tx("kusdt-output-claim-crash")
    _use_fake(pay, FakeKusdtVerifier(proof_by_txid={txid: _ok_proof(txid, MERCHANT_ADDRESS, 1_000_000)}, calls=[]))
    real_claim = pay_checkout_module._claim_kusdt_output

    async def crashing_claim(redis: Any, txid_: str, output_index: int, session_id: str) -> None:
        await real_claim(redis, txid_, output_index, session_id)
        raise RuntimeError("crash after output claim")

    monkeypatch.setattr(pay_checkout_module, "_claim_kusdt_output", crashing_claim)
    with pytest.raises(RuntimeError, match="crash after output claim"):
        await pay.client.post(f"/v1/pay/sessions/{sid}/confirm", json={"txid": txid})
    await _assert_kusdt_locks_free(pay, txid)
