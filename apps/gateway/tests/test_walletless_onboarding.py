"""Tests for Walletless Retail Merchant Onboarding: Email OTP, Passkeys, Step-Up Re-Auth, Payout Setup & Guards."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import cbor2
import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import walletless_auth
from app.config import Settings
from app.models import Merchant, PayOrder, StablecoinSettlement
from app.pay_links import _stablecoin_payout
from tests.conftest import (
    MERCHANT_ADDRESS,
    MERCHANT_KEY,
    OTHER_ADDRESS,
    OTHER_KEY,
    SettingsOverride,
    bearer,
    get_challenge,
    proof_fields,
    register,
)
from tests.test_mainnet_config_dry_run import mainnet_env

EVM_ADDR_1 = "0x1111111111111111111111111111111111111111"
EVM_ADDR_2 = "0x2222222222222222222222222222222222222222"
SOL_ADDR_1 = "11111111111111111111111111111112"


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_dec(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


class VirtualAuthenticator:
    """Minimal real FIDO2/WebAuthn P-256 authenticator for end-to-end py_webauthn verification tests."""

    def __init__(self, rp_id: str, origin: str) -> None:
        self.rp_id = rp_id
        self.origin = origin
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = uuid.uuid4().bytes + uuid.uuid4().bytes
        self.sign_count = 0

    def _cose_public_key(self) -> bytes:
        nums = self.key.public_key().public_numbers()
        x = nums.x.to_bytes(32, "big")
        y = nums.y.to_bytes(32, "big")
        cose = {1: 2, 3: -7, -1: 1, -2: x, -3: y}
        return bytes(cbor2.dumps(cose))

    def create_registration(self, challenge_b64u: str) -> dict[str, Any]:
        client_data = json.dumps(
            {
                "type": "webauthn.create",
                "challenge": challenge_b64u,
                "origin": self.origin,
                "crossOrigin": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        rp_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        flags = 0x41  # UP | AT
        aaguid = b"\x00" * 16
        cose_pub = self._cose_public_key()
        attested = aaguid + struct.pack(">H", len(self.cred_id)) + self.cred_id + cose_pub
        auth_data = rp_hash + bytes([flags]) + struct.pack(">I", self.sign_count) + attested
        attestation_obj = bytes(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data}))
        cid = _b64u(self.cred_id)
        return {
            "id": cid,
            "rawId": cid,
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64u(client_data),
                "attestationObject": _b64u(attestation_obj),
            },
        }

    def create_assertion(
        self, challenge_b64u: str, *, sign_count: int | None = None, uv: bool = False
    ) -> dict[str, Any]:
        if sign_count is None:
            self.sign_count += 1
            sc = self.sign_count
        else:
            sc = sign_count
        client_data = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": challenge_b64u,
                "origin": self.origin,
                "crossOrigin": False,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        rp_hash = hashlib.sha256(self.rp_id.encode("utf-8")).digest()
        flags = 0x05 if uv else 0x01  # UP | UV, or UP only
        auth_data = rp_hash + bytes([flags]) + struct.pack(">I", sc)
        client_hash = hashlib.sha256(client_data).digest()
        sig = self.key.sign(auth_data + client_hash, ec.ECDSA(hashes.SHA256()))
        cid = _b64u(self.cred_id)
        return {
            "id": cid,
            "rawId": cid,
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64u(client_data),
                "authenticatorData": _b64u(auth_data),
                "signature": _b64u(sig),
            },
        }


async def _signup_email_merchant(
    client: httpx.AsyncClient,
    redis: Any,
    email: str,
    display_name: str | None = None,
) -> dict[str, Any]:
    req_body: dict[str, Any] = {"email": email}
    if display_name is not None:
        req_body["display_name"] = display_name
    r1 = await client.post("/v1/auth/email/request", json=req_body)
    assert r1.status_code == 200, r1.text
    code = await redis.get(f"test_otp:{email.lower()}")
    assert code is not None
    code_str = code.decode("utf-8") if isinstance(code, bytes) else str(code)
    assert len(code_str) == 6 and code_str.isdigit()
    ver_body: dict[str, Any] = {"email": email, "code": code_str}
    if display_name is not None:
        ver_body["display_name"] = display_name
    r2 = await client.post("/v1/auth/email/verify", json=ver_body)
    assert r2.status_code == 200, r2.text
    data: dict[str, Any] = r2.json()
    return data


# ---------------------------------------------------------------- 1. Config & Migration


def test_email_dev_sink_refused_on_mainnet() -> None:
    with pytest.raises(ValueError, match="EMAIL_DEV_SINK_ENABLED=true is allowed on kaspa:testnet-10 only"):
        Settings(
            database_url="postgresql+asyncpg://u:p@localhost/db",
            redis_url="redis://localhost:6379/0",
            kaspa_network="kaspa:mainnet",
            kasgate_treasury_address="kaspa:qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqkx9awp4e",
            public_base_url="https://gw.kasgate.app",
            mainnet_strict=False,
            faucet_enabled=False,
            encryption_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
            email_dev_sink_enabled=True,
        )


async def test_multiple_walletless_merchants_nullable_kaspa_address(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    override_settings(email_dev_sink_enabled=True)
    m1 = await _signup_email_merchant(client, redis, "shop1@example.com", "Shop One")
    m2 = await _signup_email_merchant(client, redis, "shop2@example.com", "Shop Two")
    assert m1["merchant"]["kaspa_address"] is None
    assert m2["merchant"]["kaspa_address"] is None
    assert m1["is_new"] is True and m1["api_key"].startswith("kg_")
    assert m2["is_new"] is True and m2["api_key"].startswith("kg_")
    async with sessionmaker() as db:
        rows = (await db.execute(select(Merchant).where(Merchant.kaspa_address.is_(None)))).scalars().all()
        assert len(rows) >= 2


# ---------------------------------------------------------------- 2. Email OTP Auth & Security


async def test_email_otp_unavailable_without_resend_or_dev_sink(
    client: httpx.AsyncClient,
    override_settings: SettingsOverride,
) -> None:
    override_settings(resend_api_key="", email_dev_sink_enabled=False)
    r = await client.post("/v1/auth/email/request", json={"email": "nobody@example.com"})
    assert r.status_code == 503
    assert r.json()["error"] == "email_delivery_unavailable"


async def test_email_otp_mainnet_503_when_resend_unset(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for k, v in mainnet_env().items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.setenv("EMAIL_DEV_SINK_ENABLED", "false")
    mainnet_settings = Settings(_env_file=None)
    monkeypatch.setattr(walletless_auth, "get_settings", lambda: mainnet_settings)
    r = await client.post("/v1/auth/email/request", json={"email": "mainnet@example.com"})
    assert r.status_code == 503
    assert r.json()["error"] == "email_delivery_unavailable"


async def test_email_otp_signup_signin_single_use_and_bruteforce_burn(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(email_dev_sink_enabled=True)

    # 1. Sign-up
    r_req = await client.post(
        "/v1/auth/email/request", json={"email": "Alice@Example.com", "display_name": "Cafe Alice"}
    )
    assert r_req.status_code == 200
    assert r_req.json() == {"ok": True, "message": "If that email can be used, a 6-digit code has been sent."}
    code = str(await redis.get("test_otp:alice@example.com"))

    r_ver = await client.post(
        "/v1/auth/email/verify", json={"email": "alice@example.com", "code": code, "display_name": "Cafe Alice"}
    )
    assert r_ver.status_code == 200
    body = r_ver.json()
    assert body["is_new"] is True
    assert body["api_key"].startswith("kg_")
    assert body["session_token"].startswith("kgs_")
    assert body["merchant"]["email"] == "alice@example.com"
    assert body["merchant"]["email_verified_at"] is not None
    assert body["merchant"]["kaspa_address"] is None
    assert body["merchant"]["payout_configured"] is False

    # Single-use burn: replaying same OTP fails
    r_replay = await client.post("/v1/auth/email/verify", json={"email": "alice@example.com", "code": code})
    assert r_replay.status_code == 401

    # 2. Sign-in for existing verified merchant (no api_key re-issued)
    r_req2 = await client.post("/v1/auth/email/request", json={"email": "alice@example.com"})
    assert r_req2.status_code == 200
    code2 = str(await redis.get("test_otp:alice@example.com"))
    r_ver2 = await client.post("/v1/auth/email/verify", json={"email": "alice@example.com", "code": code2})
    assert r_ver2.status_code == 200
    body2 = r_ver2.json()
    assert body2["is_new"] is False
    assert "api_key" not in body2
    assert body2["session_token"].startswith("kgs_")

    # 3. Brute-force 5-attempt burn
    await client.post("/v1/auth/email/request", json={"email": "alice@example.com"})
    code3 = str(await redis.get("test_otp:alice@example.com"))
    wrong = "000000" if code3 != "000000" else "999999"
    for _ in range(5):
        r_bad = await client.post("/v1/auth/email/verify", json={"email": "alice@example.com", "code": wrong})
        assert r_bad.status_code == 401
    # 6th attempt with the real code must fail because OTP was burned
    r_burned = await client.post("/v1/auth/email/verify", json={"email": "alice@example.com", "code": code3})
    assert r_burned.status_code == 401


async def test_unverified_legacy_wallet_email_takeover_defense(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(email_dev_sink_enabled=True)
    # Register legacy wallet merchant with an unverified contact email (email_verified_at IS NULL)
    await register(client, MERCHANT_KEY, email="legacy@example.com")

    # Attacker requests Email OTP for legacy@example.com -> uniform 200, NO OTP issued!
    r = await client.post("/v1/auth/email/request", json={"email": "legacy@example.com"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "message": "If that email can be used, a 6-digit code has been sent."}
    assert await redis.get("test_otp:legacy@example.com") is None

    # Even attempting verify fails with 401
    r_ver = await client.post("/v1/auth/email/verify", json={"email": "legacy@example.com", "code": "123456"})
    assert r_ver.status_code == 401


async def test_resend_http_delivery(
    client: httpx.AsyncClient,
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[dict[str, Any]] = []

    orig_post = httpx.AsyncClient.post

    async def fake_post(self: httpx.AsyncClient, url: Any, **kwargs: Any) -> httpx.Response:
        if str(url) == "https://api.resend.com/emails":
            sent.append({"url": str(url), "headers": kwargs.get("headers"), "json": kwargs.get("json")})
            return httpx.Response(200, json={"id": "re_test_123"})
        return await orig_post(self, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    override_settings(resend_api_key="re_live_secret_key", email_from="KasGate <no-reply@kasgate.app>")

    r = await client.post("/v1/auth/email/request", json={"email": "resend@example.com"})
    assert r.status_code == 200
    assert len(sent) == 1
    assert sent[0]["url"] == "https://api.resend.com/emails"
    assert sent[0]["headers"]["Authorization"] == "Bearer re_live_secret_key"
    assert sent[0]["json"]["to"] == ["resend@example.com"]


# ---------------------------------------------------------------- 3. Passkey (WebAuthn / FIDO2)


async def test_passkey_register_login_replay_defense_and_last_factor_guard(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    override_settings(
        email_dev_sink_enabled=True,
        webauthn_rp_id="testnet.kasgate.app",
        webauthn_origins="https://testnet.kasgate.app",
    )
    signup = await _signup_email_merchant(client, redis, "passkey@example.com", "Passkey Shop")
    token = signup["session_token"]
    merchant_id = uuid.UUID(signup["merchant"]["id"])

    auth = VirtualAuthenticator("testnet.kasgate.app", "https://testnet.kasgate.app")

    # 1. Registration options & verify
    r_opt = await client.post("/v1/auth/passkey/register/options", headers=bearer(token))
    assert r_opt.status_code == 200
    reg_challenge_id = r_opt.json()["challenge_id"]
    reg_challenge = r_opt.json()["options"]["challenge"]

    reg_cred = auth.create_registration(reg_challenge)
    r_reg = await client.post(
        "/v1/auth/passkey/register/verify",
        headers=bearer(token),
        json={"challenge_id": reg_challenge_id, "credential": reg_cred, "label": "MacBook Touch ID"},
    )
    assert r_reg.status_code == 201, r_reg.text
    pk_id = r_reg.json()["id"]
    assert r_reg.json()["label"] == "MacBook Touch ID"

    # List passkeys & check /merchants/me has_passkey
    r_list = await client.get("/v1/auth/passkeys", headers=bearer(token))
    assert r_list.status_code == 200
    assert len(r_list.json()["passkeys"]) == 1
    r_me = await client.get("/v1/merchants/me", headers=bearer(token))
    assert r_me.status_code == 200
    assert r_me.json()["has_passkey"] is True

    # 2. Passwordless login (sign_count = 1)
    r_lopt = await client.post("/v1/auth/passkey/login/options", json={"email": "passkey@example.com"})
    assert r_lopt.status_code == 200
    login_cid = r_lopt.json()["challenge_id"]
    login_chal = r_lopt.json()["options"]["challenge"]
    assertion_1 = auth.create_assertion(login_chal, sign_count=1)
    r_login = await client.post(
        "/v1/auth/passkey/login/verify", json={"challenge_id": login_cid, "credential": assertion_1}
    )
    assert r_login.status_code == 200, r_login.text
    assert r_login.json()["session_token"].startswith("kgs_")

    # 3. Replay / clone defense (sign_count = 1 again <= stored 1 -> 401!)
    r_lopt2 = await client.post("/v1/auth/passkey/login/options", json={})
    assert r_lopt2.status_code == 200
    assertion_replay = auth.create_assertion(r_lopt2.json()["options"]["challenge"], sign_count=1)
    r_replay = await client.post(
        "/v1/auth/passkey/login/verify",
        json={"challenge_id": r_lopt2.json()["challenge_id"], "credential": assertion_replay},
    )
    assert r_replay.status_code == 401

    # 4. Last auth factor protection: without verified email or kaspa_address, cannot delete last passkey
    async with sessionmaker() as db:
        await db.execute(update(Merchant).where(Merchant.id == merchant_id).values(email_verified_at=None))
        await db.commit()
    r_del_blocked = await client.delete(f"/v1/auth/passkeys/{pk_id}", headers=bearer(token))
    assert r_del_blocked.status_code == 409
    assert r_del_blocked.json()["error"] == "cannot_delete_last_auth_factor"

    # Restore verified email -> passkey step-up works -> delete succeeds
    async with sessionmaker() as db:
        await db.execute(update(Merchant).where(Merchant.id == merchant_id).values(email_verified_at=datetime.now(UTC)))
        await db.commit()

    r_su_pk_opt = await client.post("/v1/auth/step-up/passkey/options", headers=bearer(token))
    assert r_su_pk_opt.status_code == 200
    assert r_su_pk_opt.json()["options"]["userVerification"] == "required"
    # A step-up assertion without user verification is rejected.
    no_uv = auth.create_assertion(r_su_pk_opt.json()["options"]["challenge"], sign_count=2)
    r_no_uv = await client.post(
        "/v1/auth/step-up/verify",
        headers=bearer(token),
        json={"method": "passkey", "challenge_id": r_su_pk_opt.json()["challenge_id"], "credential": no_uv},
    )
    assert r_no_uv.status_code == 401, r_no_uv.text

    # MEDIUM-1: a login challenge can never be used for passkey step-up.
    r_login_opt = await client.post("/v1/auth/passkey/login/options", json={})
    assert r_login_opt.status_code == 200
    login_as_stepup = auth.create_assertion(r_login_opt.json()["options"]["challenge"], sign_count=2, uv=True)
    r_cross = await client.post(
        "/v1/auth/step-up/verify",
        headers=bearer(token),
        json={
            "method": "passkey",
            "challenge_id": r_login_opt.json()["challenge_id"],
            "credential": login_as_stepup,
        },
    )
    assert r_cross.status_code == 401, r_cross.text
    assert r_cross.json()["error"] == "invalid_or_expired_challenge"
    # The login challenge was not consumed by the rejected step-up attempt.
    r_login_ok = await client.post(
        "/v1/auth/passkey/login/verify",
        json={"challenge_id": r_login_opt.json()["challenge_id"], "credential": login_as_stepup},
    )
    assert r_login_ok.status_code == 200, r_login_ok.text

    r_su_pk_opt = await client.post("/v1/auth/step-up/passkey/options", headers=bearer(token))
    assert r_su_pk_opt.status_code == 200
    su_assertion = auth.create_assertion(r_su_pk_opt.json()["options"]["challenge"], sign_count=3, uv=True)
    r_su_pk_ver = await client.post(
        "/v1/auth/step-up/verify",
        headers=bearer(token),
        json={"method": "passkey", "challenge_id": r_su_pk_opt.json()["challenge_id"], "credential": su_assertion},
    )
    assert r_su_pk_ver.status_code == 200, r_su_pk_ver.text
    assert r_su_pk_ver.json()["step_up_token"].startswith("kgsu_")

    r_del_ok = await client.delete(f"/v1/auth/passkeys/{pk_id}", headers=bearer(token))
    assert r_del_ok.status_code == 204


# ---------------------------------------------------------------- 4. Payout Setup & Step-Up Re-Auth


async def test_payout_setup_step_up_and_kaspa_linking(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    override_settings(email_dev_sink_enabled=True)
    signup = await _signup_email_merchant(client, redis, "payout@example.com", "Payout Shop")
    token = signup["session_token"]

    # Initially no payout configured
    r_p0 = await client.get("/v1/merchants/me/payout", headers=bearer(token))
    assert r_p0.status_code == 200
    assert r_p0.json()["payout_configured"] is False
    assert r_p0.json()["kaspa_address"] is None

    # Invalid EVM address -> 422
    r_bad = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": "0xnotanaddress"},
    )
    assert r_bad.status_code == 422

    # First stablecoin payout (no Kaspa wallet needed, no step-up needed)
    r_p1 = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": EVM_ADDR_1},
    )
    assert r_p1.status_code == 200, r_p1.text
    assert r_p1.json()["payout_configured"] is True
    assert r_p1.json()["kaspa_address"] is None
    assert r_p1.json()["payout_profile"]["payout_mode"] == "stablecoin"
    assert r_p1.json()["payout_profile"]["settlement_asset"] == "usdc:base"
    assert r_p1.json()["payout_profile"]["settlement_address"] == EVM_ADDR_1

    # Changing existing live stablecoin payout WITHOUT step_up_token -> 403 step_up_required
    r_no_su = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": EVM_ADDR_2},
    )
    assert r_no_su.status_code == 403
    assert r_no_su.json()["error"] == "step_up_required"

    # Step-up via email OTP
    r_su_req = await client.post("/v1/auth/step-up/email/request", headers=bearer(token))
    assert r_su_req.status_code == 200
    su_code = str(await redis.get("test_stepup_otp:payout@example.com"))
    r_su_ver = await client.post(
        "/v1/auth/step-up/verify", headers=bearer(token), json={"method": "email_otp", "code": su_code}
    )
    assert r_su_ver.status_code == 200
    su_token = r_su_ver.json()["step_up_token"]

    # Capture Resend security notice email on live payout change
    notices: list[dict[str, Any]] = []

    orig_post = httpx.AsyncClient.post

    async def fake_post(self: httpx.AsyncClient, url: Any, **kwargs: Any) -> httpx.Response:
        if str(url) == "https://api.resend.com/emails":
            notices.append({"url": str(url), "json": kwargs.get("json")})
            return httpx.Response(200, json={"id": "re_notice_1"})
        return await orig_post(self, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    override_settings(resend_api_key="re_live_notice_key")

    r_p2 = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "stablecoin",
            "settlement_asset": "usdt:solana",
            "settlement_address": SOL_ADDR_1,
            "step_up_token": su_token,
        },
    )
    assert r_p2.status_code == 200, r_p2.text
    assert r_p2.json()["payout_profile"]["settlement_asset"] == "usdt:solana"
    assert r_p2.json()["payout_profile"]["settlement_address"] == SOL_ADDR_1
    assert len(notices) == 1
    assert notices[0]["json"]["to"] == ["payout@example.com"]

    # Replaying single-use step_up_token fails with 403
    r_su_replay = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "stablecoin",
            "settlement_asset": "usdc:base",
            "settlement_address": EVM_ADDR_2,
            "step_up_token": su_token,
        },
    )
    assert r_su_replay.status_code == 403

    # A live stablecoin merchant linking a first Kaspa wallet without step-up -> 403 step_up_required
    await register(client, OTHER_KEY)
    ch_other = await get_challenge(client, address=OTHER_ADDRESS, purpose="payout_link")
    p_other = proof_fields(ch_other.challenge, OTHER_KEY)
    r_dup = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "kas",
            "kaspa_address": OTHER_ADDRESS,
            "challenge": ch_other.challenge,
            "signature": p_other["signature"],
            "pubkey_hex": p_other["public_key"],
        },
    )
    # The duplicate check runs before step-up is consumed, so a taken address is still a 409.
    assert r_dup.status_code == 409, r_dup.text
    assert r_dup.json()["error"] == "kaspa_address_already_registered"

    # Valid unique Kaspa wallet proof links kaspa_address
    ch_own = await get_challenge(client, address=MERCHANT_ADDRESS, purpose="payout_link")
    p_own = proof_fields(ch_own.challenge, MERCHANT_KEY)
    r_kas = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "kas",
            "kaspa_address": MERCHANT_ADDRESS,
            "challenge": ch_own.challenge,
            "signature": p_own["signature"],
            "pubkey_hex": p_own["public_key"],
        },
    )
    assert r_kas.status_code == 403, r_kas.text
    assert r_kas.json()["error"] == "step_up_required"

    # NIT-1: a malformed request (missing wallet proof) is refused with 422 BEFORE the step-up token is burned.
    override_settings(resend_api_key="", email_dev_sink_enabled=True)
    su_link = await _step_up_email(client, redis, token, "payout@example.com")
    r_malformed = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "kas", "kaspa_address": MERCHANT_ADDRESS, "step_up_token": su_link},
    )
    assert r_malformed.status_code == 422, r_malformed.text
    assert r_malformed.json()["error"] == "wallet_proof_required"

    ch_own2 = await get_challenge(client, address=MERCHANT_ADDRESS, purpose="payout_link")
    p_own2 = proof_fields(ch_own2.challenge, MERCHANT_KEY)
    r_kas = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "kas",
            "kaspa_address": MERCHANT_ADDRESS,
            "challenge": ch_own2.challenge,
            "signature": p_own2["signature"],
            "pubkey_hex": p_own2["public_key"],
            "step_up_token": su_link,
        },
    )
    assert r_kas.status_code == 200, r_kas.text
    assert r_kas.json()["kaspa_address"] == MERCHANT_ADDRESS
    assert r_kas.json()["payout_profile"]["payout_mode"] == "kas"

    # Step-up via wallet signature also works
    ch_su = await get_challenge(client, address=MERCHANT_ADDRESS, purpose="step_up")
    p_su = proof_fields(ch_su.challenge, MERCHANT_KEY)
    r_wsu = await client.post(
        "/v1/auth/step-up/verify",
        headers=bearer(token),
        json={
            "method": "wallet",
            "challenge": ch_su.challenge,
            "signature": p_su["signature"],
            "pubkey_hex": p_su["public_key"],
        },
    )
    assert r_wsu.status_code == 200
    assert r_wsu.json()["step_up_token"].startswith("kgsu_")


# ---------------------------------------------------------------- 5. Walletless Guards & USDC/USDT-First Flow


async def test_walletless_guards_and_stablecoin_first_pay_link_and_pos(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    override_settings(email_dev_sink_enabled=True)
    signup = await _signup_email_merchant(client, redis, "retail@example.com", "Retail Cafe")
    token = signup["session_token"]
    merchant_id = uuid.UUID(signup["merchant"]["id"])

    # --- A. No payout configured yet ---
    # Draft/inactive Pay Link allowed
    r_draft = await client.post(
        "/v1/pay/links",
        headers=bearer(token),
        json={
            "title": "Latte Draft",
            "amount_mode": "fixed",
            "fiat_amount": "5.00",
            "settlement_asset": "USDC",
            "is_active": False,
        },
    )
    assert r_draft.status_code == 201, r_draft.text
    draft_id = r_draft.json()["id"]
    assert r_draft.json()["is_active"] is False

    # Active Pay Link refused -> 409 payout_not_configured
    r_act_fail = await client.post(
        "/v1/pay/links",
        headers=bearer(token),
        json={"title": "Latte Live", "amount_mode": "fixed", "fiat_amount": "5.00", "settlement_asset": "USDC"},
    )
    assert r_act_fail.status_code == 409
    assert r_act_fail.json()["error"] == "payout_not_configured"

    # Activating draft link refused -> 409 payout_not_configured
    r_patch_fail = await client.patch(f"/v1/pay/links/{draft_id}", headers=bearer(token), json={"is_active": True})
    assert r_patch_fail.status_code == 409
    assert r_patch_fail.json()["error"] == "payout_not_configured"

    # GateKeeper 402 endpoint refused -> 409 kaspa_payout_required
    r_ep_fail = await client.post(
        "/v1/endpoints",
        headers=bearer(token),
        json={
            "name": "Weather API",
            "upstream_url": "https://example.com/weather",
            "price_currency": "KAS",
            "price_sompi": 100_000_000,
        },
    )
    assert r_ep_fail.status_code == 409
    assert r_ep_fail.json()["detail"]["error"] == "kaspa_payout_required"

    # POS charge with no payout -> 409 payout_not_configured
    r_pin = await client.post("/v1/pos/pins", headers=bearer(token), json={"label": "Counter 1", "pin": "482910"})
    assert r_pin.status_code == 201, r_pin.text
    r_pos_login = await client.post("/v1/pos/unlock", json={"merchant_id": str(merchant_id), "pin": "482910"})
    assert r_pos_login.status_code == 200, r_pos_login.text
    pos_token = r_pos_login.json()["pos_token"]
    r_pos_no_payout = await client.post(
        "/v1/pos/charges",
        headers=bearer(pos_token),
        json={"fiat_amount": "12.50", "fiat_currency": "USD", "settlement_asset": "USDC"},
    )
    assert r_pos_no_payout.status_code == 409
    assert r_pos_no_payout.json()["error"] == "payout_not_configured"

    # --- B. Configure stablecoin-only payout (kaspa_address remains NULL) ---
    r_set_sc = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": EVM_ADDR_1},
    )
    assert r_set_sc.status_code == 200

    # Verify _stablecoin_payout reads merchant_payout_profiles FIRST
    async with sessionmaker() as db:
        payout = await _stablecoin_payout(db, merchant_id, "USDC")
        assert payout == ("base", EVM_ADDR_1)

    # Activating USDC draft link now succeeds!
    r_patch_ok = await client.patch(f"/v1/pay/links/{draft_id}", headers=bearer(token), json={"is_active": True})
    assert r_patch_ok.status_code == 200, r_patch_ok.text
    assert r_patch_ok.json()["is_active"] is True
    link_slug = r_patch_ok.json()["slug"]

    # Public Pay Link USDC checkout session works with kaspa_address=NULL!
    r_pub_sess = await client.post(
        f"/v1/pay/links/public/{link_slug}/sessions",
        json={"buyer_refund_address": OTHER_ADDRESS},
    )
    assert r_pub_sess.status_code == 201, r_pub_sess.text
    assert r_pub_sess.json()["settlement_asset"] == "USDC"
    assert r_pub_sess.json()["settlement_chain"] == "base"
    assert r_pub_sess.json()["settlement_address"] == EVM_ADDR_1

    # Direct KAS Pay Link still refused -> 409 kaspa_payout_required
    r_kas_link_fail = await client.post(
        "/v1/pay/links",
        headers=bearer(token),
        json={"title": "KAS Item", "amount_mode": "fixed", "fiat_amount": "5.00", "settlement_asset": "KAS"},
    )
    assert r_kas_link_fail.status_code == 409
    assert r_kas_link_fail.json()["error"] == "kaspa_payout_required"

    # Direct KAS POS charge still refused -> 409 kaspa_payout_required
    r_pos_kas_fail = await client.post(
        "/v1/pos/charges",
        headers=bearer(pos_token),
        json={"fiat_amount": "12.50", "fiat_currency": "USD", "settlement_asset": "KAS"},
    )
    assert r_pos_kas_fail.status_code == 409
    assert r_pos_kas_fail.json()["error"] == "kaspa_payout_required"

    # Stablecoin POS charge works seamlessly with kaspa_address=NULL!
    r_pos_usdc = await client.post(
        "/v1/pos/charges",
        headers=bearer(pos_token),
        json={
            "fiat_amount": "12.50",
            "fiat_currency": "USD",
            "settlement_asset": "USDC",
            "item_label": "Latte",
            "buyer_refund_address": OTHER_ADDRESS,
        },
    )
    assert r_pos_usdc.status_code == 201, r_pos_usdc.text
    assert r_pos_usdc.json()["settlement_asset"] == "USDC"
    assert r_pos_usdc.json()["settlement_chain"] == "base"
    assert r_pos_usdc.json()["settlement_address"] == EVM_ADDR_1

    # GateKeeper 402 endpoint still refused for stablecoin-only merchant -> 409 kaspa_payout_required
    r_ep_still_fail = await client.post(
        "/v1/endpoints",
        headers=bearer(token),
        json={
            "name": "Weather API",
            "upstream_url": "https://example.com/weather",
            "price_currency": "KAS",
            "price_sompi": 100_000_000,
        },
    )
    assert r_ep_still_fail.status_code == 409
    assert r_ep_still_fail.json()["detail"]["error"] == "kaspa_payout_required"


async def _step_up_email(client: httpx.AsyncClient, redis: Any, token: str, email: str) -> str:
    r_req = await client.post("/v1/auth/step-up/email/request", headers=bearer(token))
    assert r_req.status_code == 200, r_req.text
    code = str(await redis.get(f"test_stepup_otp:{email}"))
    r_ver = await client.post(
        "/v1/auth/step-up/verify", headers=bearer(token), json={"method": "email_otp", "code": code}
    )
    assert r_ver.status_code == 200, r_ver.text
    return str(r_ver.json()["step_up_token"])


# ---------------------------------------------------------------- red-team follow-up regressions


async def test_email_otp_concurrent_redemption_succeeds_once(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(email_dev_sink_enabled=True)
    email = "race@example.com"
    assert (await client.post("/v1/auth/email/request", json={"email": email})).status_code == 200
    code = str(await redis.get(f"test_otp:{email}"))
    results = await asyncio.gather(
        *[client.post("/v1/auth/email/verify", json={"email": email, "code": code}) for _ in range(6)]
    )
    statuses = sorted(r.status_code for r in results)
    assert statuses == [200, 401, 401, 401, 401, 401], statuses


async def test_email_otp_concurrent_failures_respect_attempt_cap(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(email_dev_sink_enabled=True)
    email = "cap@example.com"
    assert (await client.post("/v1/auth/email/request", json={"email": email})).status_code == 200
    code = str(await redis.get(f"test_otp:{email}"))
    wrong = "000000" if code != "000000" else "111111"
    results = await asyncio.gather(
        *[client.post("/v1/auth/email/verify", json={"email": email, "code": wrong}) for _ in range(5)]
    )
    assert all(r.status_code == 401 for r in results)
    # Five failed attempts burn the code: the correct code no longer works.
    r_after = await client.post("/v1/auth/email/verify", json={"email": email, "code": code})
    assert r_after.status_code == 401


async def test_live_kaspa_merchant_adding_stablecoin_requires_step_up(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(email_dev_sink_enabled=True)
    created = await register(client, MERCHANT_KEY, email="kaslive@example.com")
    token = created.session_token
    body = {"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": EVM_ADDR_1}
    r = await client.put("/v1/merchants/me/payout", headers=bearer(token), json=body)
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "step_up_required"


async def test_switching_payout_mode_on_live_merchant_requires_step_up(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
) -> None:
    override_settings(email_dev_sink_enabled=True)
    signup = await _signup_email_merchant(client, redis, "modes@example.com")
    token = signup["session_token"]
    r1 = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": EVM_ADDR_1},
    )
    assert r1.status_code == 200, r1.text

    # Link a Kaspa address too (live payout exists, so step-up is required).
    su_link = await _step_up_email(client, redis, token, "modes@example.com")
    ch = await get_challenge(client, address=MERCHANT_ADDRESS, purpose="payout_link")
    proof = proof_fields(ch.challenge, MERCHANT_KEY)
    r_link = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "stablecoin",
            "settlement_asset": "usdc:base",
            "settlement_address": EVM_ADDR_1,
            "kaspa_address": MERCHANT_ADDRESS,
            "challenge": ch.challenge,
            "signature": proof["signature"],
            "pubkey_hex": proof["public_key"],
            "step_up_token": su_link,
        },
    )
    assert r_link.status_code == 200, r_link.text

    # Switching payout_mode only, without step-up -> 403.
    r_mode = await client.put("/v1/merchants/me/payout", headers=bearer(token), json={"payout_mode": "kas"})
    assert r_mode.status_code == 403, r_mode.text
    assert r_mode.json()["error"] == "step_up_required"

    su_mode = await _step_up_email(client, redis, token, "modes@example.com")
    r_ok = await client.put(
        "/v1/merchants/me/payout", headers=bearer(token), json={"payout_mode": "kas", "step_up_token": su_mode}
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["payout_profile"]["payout_mode"] == "kas"


async def _seed_stablecoin_settlement(sessionmaker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> None:
    now = datetime.now(UTC)
    order_id = uuid.uuid4()
    async with sessionmaker() as db:
        db.add(
            PayOrder(
                id=order_id,
                session_id=f"pay_{uuid.uuid4().hex[:24]}",
                merchant_id=merchant_id,
                status="settled",
                reconciliation_status="stablecoin_settled",
                merchant_authenticated=True,
                settlement_asset="USDC",
                settlement_chain="base",
                rail="usdc:base",
                settlement_address=EVM_ADDR_1,
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("10.00"),
                gross_sompi=100_000_000,
                kas_usd_rate=Decimal("0.10"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=100_000_000,
                net_settlement_usd=Decimal("10.00"),
                receipt_id=f"rcpt_{uuid.uuid4().hex[:16]}",
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
                settled_at=now,
            )
        )
        await db.flush()
        db.add(
            StablecoinSettlement(
                id=uuid.uuid4(),
                pay_order_id=order_id,
                merchant_id=merchant_id,
                network="kaspa:testnet-10",
                rail="base:usdc",
                provider="mock",
                merchant_payout_usd=Decimal("10"),
                merchant_payout_address=EVM_ADDR_1,
                buyer_refund_address=OTHER_ADDRESS,
                swap_deposit_address=MERCHANT_ADDRESS,
                treasury_address=MERCHANT_ADDRESS,
                swap_input_sompi=100_000_000,
                protocol_fee_sompi=0,
                total_buyer_sompi=100_000_000,
                oracle_kas_usd=Decimal("0.10"),
                oracle_sources_used=1,
                oracle_dispersion_bps=0,
                spread_bps=0,
                rate_id="seed",
                quote_expires_at=now + timedelta(minutes=15),
                swap_order_id="seed-" + uuid.uuid4().hex,
                created_at=now,
            )
        )
        await db.commit()


async def test_stablecoin_settlement_backed_merchant_requires_step_up(
    client: httpx.AsyncClient,
    redis: Any,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    override_settings(email_dev_sink_enabled=True)
    signup = await _signup_email_merchant(client, redis, "settled@example.com")
    token = signup["session_token"]
    merchant_id = uuid.UUID(signup["merchant"]["id"])
    await _seed_stablecoin_settlement(sessionmaker, merchant_id)

    # LOW-5: the profile response counts the prior stablecoin settlement as a configured payout.
    r_me = await client.get("/v1/merchants/me", headers=bearer(token))
    assert r_me.status_code == 200
    assert r_me.json()["payout_configured"] is True

    r = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={"payout_mode": "stablecoin", "settlement_asset": "usdc:base", "settlement_address": EVM_ADDR_2},
    )
    assert r.status_code == 403, r.text
    assert r.json()["error"] == "step_up_required"
    su = await _step_up_email(client, redis, token, "settled@example.com")
    r_ok = await client.put(
        "/v1/merchants/me/payout",
        headers=bearer(token),
        json={
            "payout_mode": "stablecoin",
            "settlement_asset": "usdc:base",
            "settlement_address": EVM_ADDR_2,
            "step_up_token": su,
        },
    )
    assert r_ok.status_code == 200, r_ok.text
