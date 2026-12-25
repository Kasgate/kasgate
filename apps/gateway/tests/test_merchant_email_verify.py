"""Merchant email verification for wallet signed up merchants: /api/merchant/email/request and /verify."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import merchant_email_verify
from app.merchant_email_verify import OTP_SCOPE, dev_sink_key
from app.models import Merchant
from app.security import generate_api_key, hash_api_key
from app.walletless_auth import _otp_redis_key
from tests.conftest import MERCHANT_KEY, SettingsOverride, bearer, login, register

REQUEST = "/api/merchant/email/request"
VERIFY = "/api/merchant/email/verify"


async def make_merchant(
    maker: async_sessionmaker[AsyncSession], *, email: str | None = None, verified: bool = False
) -> tuple[uuid.UUID, str]:
    key = generate_api_key()
    merchant = Merchant(
        display_name="Wallet Shop",
        api_key_hash=hash_api_key(key),
        email=email,
        email_verified_at=datetime.now(UTC) if verified else None,
    )
    async with maker() as session:
        session.add(merchant)
        await session.commit()
        return merchant.id, key


async def load(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID) -> Merchant:
    async with maker() as session:
        row = await session.get(Merchant, merchant_id)
        assert row is not None
        return row


async def sink_code(redis: Any, merchant_id: uuid.UUID, email: str) -> str:
    code = await redis.get(dev_sink_key(merchant_id, email))
    assert code is not None
    text = code.decode("utf-8") if isinstance(code, bytes) else str(code)
    assert len(text) == 6 and text.isdigit()
    return text


def wrong_code(code: str) -> str:
    return "000000" if code != "000000" else "999999"


async def showcase_email_verified(client: httpx.AsyncClient, key: str) -> bool:
    r = await client.get("/api/merchant/showcase", headers=bearer(key))
    assert r.status_code == 200, r.text
    return bool(r.json()["eligibility"]["email_verified"])


@pytest.fixture(autouse=True)
def _dev_sink(override_settings: SettingsOverride) -> None:
    override_settings(email_dev_sink_enabled=True)


# ---------------------------------------------------------------- happy paths


async def test_wallet_merchant_without_email_verifies_and_becomes_showcase_eligible(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    created = await register(client, MERCHANT_KEY)
    key = created.api_key
    me = await client.get("/api/merchant/showcase", headers=bearer(key))
    merchant_id = (await load_by_key(sessionmaker, key)).id
    assert me.json()["eligibility"]["email_verified"] is False

    r = await client.post(REQUEST, json={"email": "  Shop@Example.COM "}, headers=bearer(key))
    assert r.status_code == 200, r.text
    assert r.json() == {"sent": True}
    assert r.headers["cache-control"] == "no-store"
    code = await sink_code(redis, merchant_id, "shop@example.com")

    v = await client.post(VERIFY, json={"email": "SHOP@example.com", "code": code}, headers=bearer(key))
    assert v.status_code == 200, v.text
    assert v.headers["cache-control"] == "no-store"
    body = v.json()
    assert body["email"] == "shop@example.com"
    assert body["email_verified"] is True
    assert datetime.fromisoformat(body["email_verified_at"]).tzinfo is not None

    row = await load(sessionmaker, merchant_id)
    assert row.email == "shop@example.com"
    assert row.email_verified_at is not None
    assert await showcase_email_verified(client, key) is True

    # The newly verified email can now sign in through the normal email OTP login.
    login_req = await client.post("/v1/auth/email/request", json={"email": "shop@example.com"})
    assert login_req.status_code == 200
    assert await redis.get("test_otp:shop@example.com") is not None


async def load_by_key(maker: async_sessionmaker[AsyncSession], key: str) -> Merchant:
    async with maker() as session:
        row = (await session.execute(select(Merchant).where(Merchant.api_key_hash == hash_api_key(key)))).scalar_one()
        return row


async def test_session_token_auth_works(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await register(client, MERCHANT_KEY)
    session = await login(client, MERCHANT_KEY)
    token = session.session_token
    r = await client.post(REQUEST, json={"email": "session@example.com"}, headers=bearer(token))
    assert r.status_code == 200, r.text
    row = await load_by_key_address(sessionmaker)
    code = await sink_code(redis, row.id, "session@example.com")
    v = await client.post(VERIFY, json={"email": "session@example.com", "code": code}, headers=bearer(token))
    assert v.status_code == 200, v.text
    assert v.json()["email_verified"] is True


async def load_by_key_address(maker: async_sessionmaker[AsyncSession]) -> Merchant:
    async with maker() as session:
        rows = (await session.execute(select(Merchant))).scalars().all()
        assert len(rows) == 1
        return rows[0]


@pytest.mark.parametrize("verify_email", ["old@example.com", "new@example.com"])
async def test_unverified_contact_email_same_or_new(
    client: httpx.AsyncClient,
    redis: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    verify_email: str,
) -> None:
    created = await register(client, MERCHANT_KEY, email="old@example.com")
    key = created.api_key
    before = await load_by_key(sessionmaker, key)
    assert before.email == "old@example.com" and before.email_verified_at is None

    r = await client.post(REQUEST, json={"email": verify_email}, headers=bearer(key))
    assert r.status_code == 200, r.text
    assert r.json() == {"sent": True}
    code = await sink_code(redis, before.id, verify_email)
    v = await client.post(VERIFY, json={"email": verify_email, "code": code}, headers=bearer(key))
    assert v.status_code == 200, v.text
    after = await load(sessionmaker, before.id)
    assert after.email == verify_email
    assert after.email_verified_at is not None
    assert await showcase_email_verified(client, key) is True


async def test_already_verified_same_email_is_idempotent(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, key = await make_merchant(sessionmaker, email="done@example.com", verified=True)
    stamp = (await load(sessionmaker, merchant_id)).email_verified_at
    r = await client.post(REQUEST, json={"email": "Done@example.com"}, headers=bearer(key))
    assert r.status_code == 200
    assert r.json() == {"sent": False, "already_verified": True, "email": "done@example.com"}
    assert await redis.get(dev_sink_key(merchant_id, "done@example.com")) is None
    assert (await load(sessionmaker, merchant_id)).email_verified_at == stamp


# ---------------------------------------------------------------- OTP failures


async def test_wrong_expired_replay_and_lockout(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, key = await make_merchant(sessionmaker)
    h = bearer(key)

    # wrong code
    assert (await client.post(REQUEST, json={"email": "a@example.com"}, headers=h)).status_code == 200
    code = await sink_code(redis, merchant_id, "a@example.com")
    bad = await client.post(VERIFY, json={"email": "a@example.com", "code": wrong_code(code)}, headers=h)
    assert bad.status_code == 401
    assert bad.json()["error"] == "invalid_or_expired_code"
    assert bad.headers["cache-control"] == "no-store"
    ok = await client.post(VERIFY, json={"email": "a@example.com", "code": code}, headers=h)
    assert ok.status_code == 200, ok.text
    # single use replay
    replay = await client.post(VERIFY, json={"email": "a@example.com", "code": code}, headers=h)
    assert replay.status_code == 401

    # expired (TTL elapsed: the stored record is gone); a fresh unverified merchant, since a verified
    # email cannot be replaced by a different address.
    merchant_id, key = await make_merchant(sessionmaker)
    h = bearer(key)
    assert (await client.post(REQUEST, json={"email": "b@example.com"}, headers=h)).status_code == 200
    code_b = await sink_code(redis, merchant_id, "b@example.com")
    await redis.delete(_otp_redis_key(OTP_SCOPE, f"{merchant_id}:b@example.com"))
    expired = await client.post(VERIFY, json={"email": "b@example.com", "code": code_b}, headers=h)
    assert expired.status_code == 401

    # brute force lockout: 5 wrong attempts burn the code
    merchant_id, key = await make_merchant(sessionmaker)
    h = bearer(key)
    assert (await client.post(REQUEST, json={"email": "c@example.com"}, headers=h)).status_code == 200
    code_c = await sink_code(redis, merchant_id, "c@example.com")
    for _ in range(5):
        r = await client.post(VERIFY, json={"email": "c@example.com", "code": wrong_code(code_c)}, headers=h)
        assert r.status_code == 401
    burned = await client.post(VERIFY, json={"email": "c@example.com", "code": code_c}, headers=h)
    assert burned.status_code == 401
    row = await load(sessionmaker, merchant_id)
    assert row.email is None and row.email_verified_at is None


async def test_code_is_bound_to_the_requested_email(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, key = await make_merchant(sessionmaker)
    assert (await client.post(REQUEST, json={"email": "one@example.com"}, headers=bearer(key))).status_code == 200
    code = await sink_code(redis, merchant_id, "one@example.com")
    r = await client.post(VERIFY, json={"email": "two@example.com", "code": code}, headers=bearer(key))
    assert r.status_code == 401
    assert (await load(sessionmaker, merchant_id)).email is None


async def test_cross_merchant_and_cross_scope_isolation(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    a_id, a_key = await make_merchant(sessionmaker)
    b_id, b_key = await make_merchant(sessionmaker)
    assert (await client.post(REQUEST, json={"email": "shared@example.com"}, headers=bearer(a_key))).status_code == 200
    code_a = await sink_code(redis, a_id, "shared@example.com")

    # Merchant B cannot redeem merchant A's code, and B never requested one.
    r = await client.post(VERIFY, json={"email": "shared@example.com", "code": code_a}, headers=bearer(b_key))
    assert r.status_code == 401
    assert (await load(sessionmaker, b_id)).email is None

    # A login scope code for the same email cannot be redeemed here.
    login_code = "424242"
    from app.walletless_auth import _store_otp

    await _store_otp(redis, scope="login", subject="login@example.com", code=login_code)
    r = await client.post(VERIFY, json={"email": "login@example.com", "code": login_code}, headers=bearer(a_key))
    assert r.status_code == 401
    await _store_otp(redis, scope="step_up", subject=str(a_id), code=login_code)
    r = await client.post(VERIFY, json={"email": "login@example.com", "code": login_code}, headers=bearer(a_key))
    assert r.status_code == 401

    # Merchant A's own code still works.
    ok = await client.post(VERIFY, json={"email": "shared@example.com", "code": code_a}, headers=bearer(a_key))
    assert ok.status_code == 200, ok.text


# ---------------------------------------------------------------- duplicates


async def test_duplicate_email_conflicts_on_request_case_insensitive(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    await make_merchant(sessionmaker, email="Taken@Example.com", verified=False)
    _, key = await make_merchant(sessionmaker)
    r = await client.post(REQUEST, json={"email": "taken@example.com"}, headers=bearer(key))
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "email_already_registered"
    assert r.headers["cache-control"] == "no-store"

    await make_merchant(sessionmaker, email="verified@example.com", verified=True)
    r = await client.post(REQUEST, json={"email": "verified@example.com"}, headers=bearer(key))
    assert r.status_code == 409


async def test_duplicate_email_race_on_verify(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, key = await make_merchant(sessionmaker)
    assert (await client.post(REQUEST, json={"email": "race@example.com"}, headers=bearer(key))).status_code == 200
    code = await sink_code(redis, merchant_id, "race@example.com")
    # Another merchant claims the email between request and verify.
    await make_merchant(sessionmaker, email="race@example.com", verified=True)
    r = await client.post(VERIFY, json={"email": "race@example.com", "code": code}, headers=bearer(key))
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "email_already_registered"
    row = await load(sessionmaker, merchant_id)
    assert row.email is None and row.email_verified_at is None


async def test_integrity_error_maps_to_409(
    client: httpx.AsyncClient,
    redis: Any,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merchant_id, key = await make_merchant(sessionmaker)
    assert (await client.post(REQUEST, json={"email": "boom@example.com"}, headers=bearer(key))).status_code == 200
    code = await sink_code(redis, merchant_id, "boom@example.com")

    async def fail_commit(self: AsyncSession) -> None:
        from sqlalchemy.exc import IntegrityError

        raise IntegrityError("UPDATE merchants", {}, Exception("duplicate key"))

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)
    r = await client.post(VERIFY, json={"email": "boom@example.com", "code": code}, headers=bearer(key))
    monkeypatch.undo()
    assert r.status_code == 409, r.text
    assert (await load(sessionmaker, merchant_id)).email_verified_at is None


# ---------------------------------------------------------------- auth, validation, limits, delivery


@pytest.mark.parametrize("path", [REQUEST, VERIFY])
async def test_unauthenticated_is_401(client: httpx.AsyncClient, path: str) -> None:
    body = {"email": "x@example.com"} if path == REQUEST else {"email": "x@example.com", "code": "123456"}
    r = await client.post(path, json=body)
    assert r.status_code == 401
    r = await client.post(path, json=body, headers=bearer("kg_" + "0" * 40))
    assert r.status_code == 401


async def test_validation_errors(client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
    _, key = await make_merchant(sessionmaker)
    h = bearer(key)
    for bad in ["not-an-email", "", "a@", "@b.com", "x" * 330 + "@example.com"]:
        assert (await client.post(REQUEST, json={"email": bad}, headers=h)).status_code == 422, bad
    assert (await client.post(REQUEST, json={"email": "ok@example.com", "extra": 1}, headers=h)).status_code == 422
    for bad_code in ["12345", "1234567", "abcdef", 123456, None]:
        r = await client.post(VERIFY, json={"email": "ok@example.com", "code": bad_code}, headers=h)
        assert r.status_code == 422, bad_code
    assert (await client.post(VERIFY, json={"email": "nope", "code": "123456"}, headers=h)).status_code == 422


async def test_request_rate_limited_per_merchant(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, key = await make_merchant(sessionmaker)
    for i in range(5):
        r = await client.post(REQUEST, json={"email": f"m{i}@example.com"}, headers=bearer(key))
        assert r.status_code == 200, r.text
    r = await client.post(REQUEST, json={"email": "m9@example.com"}, headers=bearer(key))
    assert r.status_code == 429
    assert "retry-after" in r.headers


async def test_request_rate_limited_per_email(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    keys = [(await make_merchant(sessionmaker))[1] for _ in range(6)]
    for key in keys[:5]:
        r = await client.post(REQUEST, json={"email": "Target@example.com"}, headers=bearer(key))
        assert r.status_code == 200, r.text
    r = await client.post(REQUEST, json={"email": "target@example.com"}, headers=bearer(keys[5]))
    assert r.status_code == 429
    assert "retry-after" in r.headers


async def test_verify_rate_limited_per_merchant(
    client: httpx.AsyncClient, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    _, key = await make_merchant(sessionmaker)
    for _ in range(10):
        r = await client.post(VERIFY, json={"email": "v@example.com", "code": "111111"}, headers=bearer(key))
        assert r.status_code == 401
    r = await client.post(VERIFY, json={"email": "v@example.com", "code": "111111"}, headers=bearer(key))
    assert r.status_code == 429
    assert "retry-after" in r.headers


async def test_mail_not_configured_returns_503(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    override_settings: SettingsOverride,
) -> None:
    override_settings(resend_api_key="", email_dev_sink_enabled=False)
    _, key = await make_merchant(sessionmaker)
    r = await client.post(REQUEST, json={"email": "nomail@example.com"}, headers=bearer(key))
    assert r.status_code == 503
    assert r.json()["error"] == "email_delivery_unavailable"
    assert r.headers["cache-control"] == "no-store"


async def test_delivery_failure_returns_503(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("delivery down")

    monkeypatch.setattr(merchant_email_verify, "_deliver_email", boom)
    _, key = await make_merchant(sessionmaker)
    r = await client.post(REQUEST, json={"email": "down@example.com"}, headers=bearer(key))
    assert r.status_code == 503
    assert r.json()["error"] == "email_delivery_unavailable"


# ---------------------------------------------------------------- verified email cannot be replaced


async def test_verified_email_cannot_be_replaced(
    client: httpx.AsyncClient, redis: Any, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    merchant_id, key = await make_merchant(sessionmaker, email="pending@example.com", verified=False)
    h = bearer(key)

    # An OTP for a different address is issued while the contact email is still unverified.
    r = await client.post(REQUEST, json={"email": "other@example.com"}, headers=h)
    assert r.status_code == 200, r.text
    stale_code = await sink_code(redis, merchant_id, "other@example.com")

    # The merchant then verifies its own contact email.
    r = await client.post(REQUEST, json={"email": "pending@example.com"}, headers=h)
    assert r.status_code == 200, r.text
    code = await sink_code(redis, merchant_id, "pending@example.com")
    v = await client.post(VERIFY, json={"email": "pending@example.com", "code": code}, headers=h)
    assert v.status_code == 200, v.text
    before = await load(sessionmaker, merchant_id)
    assert before.email == "pending@example.com" and before.email_verified_at is not None

    # Requesting a code for a different address is refused.
    r = await client.post(REQUEST, json={"email": "Other@Example.com"}, headers=h)
    assert r.status_code == 409, r.text
    assert r.json()["error"] == "email_already_verified"
    assert r.json()["detail"] == "An email address is already verified on this account."
    assert r.headers["cache-control"] == "no-store"
    assert await redis.get(dev_sink_key(merchant_id, "other@example.com")) == stale_code

    # The code stored before verification cannot replace the verified email.
    v = await client.post(VERIFY, json={"email": "other@example.com", "code": stale_code}, headers=h)
    assert v.status_code == 409, v.text
    assert v.json()["error"] == "email_already_verified"
    assert v.json()["detail"] == "An email address is already verified on this account."
    assert v.headers["cache-control"] == "no-store"

    after = await load(sessionmaker, merchant_id)
    assert after.email == "pending@example.com"
    assert after.email_verified_at == before.email_verified_at

    # The same verified address stays idempotent on request.
    r = await client.post(REQUEST, json={"email": "PENDING@example.com"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"sent": False, "already_verified": True, "email": "pending@example.com"}
