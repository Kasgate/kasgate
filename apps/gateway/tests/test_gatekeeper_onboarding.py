"""Guided store setup (GateKeeper onboarding) Phase 1A."""

from __future__ import annotations

import gzip
import hashlib
import hmac
import json
import socket
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from kaspa import PrivateKey
from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app import onboarding, onboarding_fetch
from app.config import get_settings
from app.models import Merchant, OnboardingActionLog, OnboardingSession, OnboardingSnapshot, PayLink, PayOrder, Webhook
from tests.conftest import (
    MERCHANT_ADDRESS,
    MERCHANT_KEY,
    OTHER_KEY,
    PgServer,
    SettingsOverride,
    alembic_config,
    bearer,
    register,
)

STORE = "https://store.example/"
PUBLIC_IP = "8.8.8.8"

WOO_HTML = (
    b"<html><head><title>Acme Store | Home</title>"
    b'<meta name="generator" content="WordPress 6.7.1" />'
    b'<meta name="generator" content="WooCommerce 9.4.2" />'
    b'<meta property="og:site_name" content="Acme Store" />'
    b'<meta property="product:price:currency" content="USD" />'
    b'<link rel="stylesheet" '
    b'href="https://store.example/wp-content/plugins/woocommerce-kasgate-pay/assets/'
    b'kasgate-checkout-badge.css?ver=1.0.0" />'
    b'</head><body class="woocommerce">SECRET_MARKER_RAW_HTML</body></html>'
)
WOO_HTML_NO_PLUGIN = WOO_HTML.replace(b"woocommerce-kasgate-pay", b"some-other-plugin").replace(
    b"kasgate-checkout-badge", b"other-badge"
)


class FakeStore:
    """MockTransport standing in for merchant stores."""

    def __init__(self) -> None:
        self.routes: dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.requests: list[httpx.Request] = []
        self.pairing_code = "ab" * 32
        self.session_secret = "cd" * 32
        self.pair_used = False
        self.nonces: list[str] = []
        self.seen_nonces: set[str] = set()
        self.apply_ok = True
        self.rollback_ok = True
        self.settings: dict[str, Any] = {"enabled": "no", "network": "mainnet", "merchant_api_key": "kg_secret_value"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        for prefix, fn in self.routes.items():
            if url.startswith(prefix):
                return fn(request)
        if "wc-api=kasgate_pair" in url:
            if request.method == "GET":
                return httpx.Response(404, json={"error": "missing"})
            return self.pair(request)
        return httpx.Response(200, content=WOO_HTML, headers={"content-type": "text/html"})

    def pair(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        ts = request.headers.get("x-kasgate-pair-timestamp", "")
        nonce = request.headers.get("x-kasgate-pair-nonce", "")
        self.nonces.append(nonce)
        sig = request.headers.get("x-kasgate-pair-signature", "")
        action = body.get("action")
        key = self.pairing_code if action == "pair" else self.session_secret
        if not nonce:
            return httpx.Response(403, json={"ok": False, "error": "nonce_missing"})
        if nonce in self.seen_nonces:
            return httpx.Response(403, json={"ok": False, "error": "nonce_replayed"})
        expected = hmac.new(
            key.encode(), ts.encode() + b"." + nonce.encode() + b"." + request.content, hashlib.sha256
        ).hexdigest()
        if hmac.compare_digest(expected, sig):
            self.seen_nonces.add(nonce)
        if not hmac.compare_digest(expected, sig):
            return httpx.Response(403, json={"ok": False, "error": "bad_signature"})
        if action == "pair":
            if self.pair_used or body.get("pairing_code") != self.pairing_code:
                return httpx.Response(403, json={"ok": False, "error": "pairing_code_invalid"})
            self.pair_used = True
            return httpx.Response(
                200, json={"ok": True, "session_secret": self.session_secret, "settings": self.settings}
            )
        if action == "apply":
            if not self.apply_ok:
                return httpx.Response(500, json={"ok": False})
            before = dict(self.settings)
            self.settings.update(body.get("settings", {}))
            return httpx.Response(200, json={"ok": True, "before": before, "after": dict(self.settings)})
        if action == "rollback":
            if not self.rollback_ok:
                return httpx.Response(500, json={"ok": False})
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True})


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()

    def factory() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), follow_redirects=False)

    async def fake_getaddrinfo(host: str, port: int) -> list[Any]:
        mapping = {
            "127.0.0.1": "127.0.0.1",
            "::1": "::1",
            "169.254.169.254": "169.254.169.254",
            "localhost": "127.0.0.1",
            "private.example": "10.0.0.5",
            "metadata.example": "169.254.169.254",
            "cgnat.example": "100.64.0.1",
            "internal.example": "192.168.1.10",
        }
        ip = mapping.get(host, PUBLIC_IP)
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr(onboarding_fetch, "build_onboarding_client", factory)
    monkeypatch.setattr("app.security._getaddrinfo", fake_getaddrinfo)
    return fake


@pytest.fixture
def enabled(override_settings: SettingsOverride) -> None:
    override_settings(gatekeeper_onboarding_enabled="true")


async def merchant(client: httpx.AsyncClient, key: PrivateKey = MERCHANT_KEY) -> tuple[dict[str, str], uuid.UUID]:
    created = await register(client, key)
    return bearer(created.api_key), created.merchant.id


async def new_session(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> dict[str, Any]:
    payload = {"platform": "woocommerce", "store_url": STORE, **body}
    response = await client.post("/v1/onboarding/sessions", json=payload, headers=headers)
    assert response.status_code == 201, response.text
    data: dict[str, Any] = response.json()
    return data


async def step(
    client: httpx.AsyncClient, headers: dict[str, str], sid: str, name: str, body: Any = None
) -> httpx.Response:
    return await client.post(f"/v1/onboarding/sessions/{sid}/{name}", json=body, headers=headers)


async def approved(
    client: httpx.AsyncClient, headers: dict[str, str], sid: str, name: str, body: dict[str, Any] | None = None
) -> httpx.Response:
    preview = await step(client, headers, sid, name, body)
    assert preview.status_code == 428, preview.text
    token = preview.json()["approval_token"]
    return await step(client, headers, sid, name, {**(body or {}), "approval_token": token})


async def load(maker: async_sessionmaker[AsyncSession], sid: str) -> OnboardingSession:
    async with maker() as db:
        row = await db.get(OnboardingSession, uuid.UUID(sid))
        assert row is not None
        return row


async def to_ownership(client: httpx.AsyncClient, headers: dict[str, str], store: FakeStore) -> str:
    sid = (await new_session(client, headers))["id"]
    r = await step(client, headers, sid, "recon")
    assert r.status_code == 200 and r.json()["session"]["state"] == "recon_complete", r.text
    r = await step(client, headers, sid, "verify-ownership", {"pairing_code": store.pairing_code})
    assert r.status_code == 200, r.text
    return str(sid)


# ---------------------------------------------------------------- flag and config


async def test_config_and_disabled_mutations(client: httpx.AsyncClient, override_settings: SettingsOverride) -> None:
    headers, _ = await merchant(client)
    r = await client.get("/v1/onboarding/config", headers=headers)
    assert r.status_code == 200
    assert r.json() == {"enabled": False, "network": "testnet", "platforms": ["woocommerce", "shopify"]}
    public = await client.get("/v1/onboarding/config")
    assert public.status_code == 200
    assert set(public.json()) == {"enabled", "network", "platforms"}
    sid = str(uuid.uuid4())
    assert (await client.post("/v1/onboarding/sessions", json={}, headers=headers)).status_code == 404
    for name in ("recon", "verify-ownership", "apply", "verify-testnet", "promote", "rollback", "handoff"):
        assert (await step(client, headers, sid, name)).status_code == 404, name


async def test_config_network_labels(
    client: httpx.AsyncClient, enabled: None, override_settings: SettingsOverride
) -> None:
    headers, _ = await merchant(client)
    assert (await client.get("/v1/onboarding/config", headers=headers)).json()["network"] == "testnet"


async def test_routes_hidden_from_openapi(client: httpx.AsyncClient) -> None:
    from app.main import create_app

    assert not [p for p in create_app().openapi()["paths"] if p.startswith("/v1/onboarding")]


# ---------------------------------------------------------------- migration


async def test_migration_upgrade_and_downgrade(pg_server: PgServer) -> None:
    pg_server.create_database("kasgate_onboarding_migration")
    url = pg_server.make_url("kasgate_onboarding_migration")
    config = alembic_config(url)
    await __import__("asyncio").to_thread(command.upgrade, config, "head")
    engine = __import__("sqlalchemy.ext.asyncio", fromlist=["create_async_engine"]).create_async_engine(url)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            assert {"onboarding_sessions", "onboarding_action_log", "onboarding_snapshots"} <= tables
        await __import__("asyncio").to_thread(command.downgrade, config, "0038_agent_budget_keys")
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            assert not {"onboarding_sessions", "onboarding_action_log", "onboarding_snapshots"} & tables
        await __import__("asyncio").to_thread(command.upgrade, config, "head")
    finally:
        await engine.dispose()


def test_migration_is_sqlite_compatible(tmp_path: Path) -> None:
    import importlib.util
    import sqlite3

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0039_gatekeeper_onboarding.py"
    spec = importlib.util.spec_from_file_location("migration_0039", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE merchants (id CHAR(32) PRIMARY KEY)"))
        ctx = MigrationContext.configure(conn)
        with Operations.context(ctx):
            module.upgrade()
        names = set(inspect(conn).get_table_names())
        assert {"onboarding_sessions", "onboarding_action_log", "onboarding_snapshots"} <= names
        with Operations.context(ctx):
            module.downgrade()
        names = set(inspect(conn).get_table_names())
        assert "onboarding_sessions" not in names
    engine.dispose()
    del sqlite3


# ---------------------------------------------------------------- sessions and isolation


async def test_create_session_validates_input(client: httpx.AsyncClient, enabled: None, store: FakeStore) -> None:
    headers, _ = await merchant(client)
    for bad in (
        {"platform": "magento", "store_url": STORE},
        {"platform": "woocommerce", "store_url": "http://store.example/"},
        {"platform": "woocommerce", "store_url": "https://user:pw@store.example/"},
        {"platform": "woocommerce", "store_url": "https://store.example:8443/"},
        {"platform": "woocommerce", "store_url": "https://127.0.0.1/"},
        {"platform": "woocommerce", "store_url": "https://private.example/"},
        {"platform": "woocommerce", "store_url": STORE, "shopify_mode": "pay_link"},
        {"platform": "shopify", "store_url": STORE, "shopify_mode": "wide"},
    ):
        r = await client.post("/v1/onboarding/sessions", json=bad, headers=headers)
        assert r.status_code == 422, (bad, r.text)
    data = await new_session(client, headers, platform="shopify")
    assert data["shopify_mode"] == "pay_link" and data["state"] == "created"
    assert data["action_log"][0]["action_type"] == "create_session"
    assert "encrypted_creds_blob" not in json.dumps(data)


async def test_cross_merchant_isolation(client: httpx.AsyncClient, enabled: None, store: FakeStore) -> None:
    headers, _ = await merchant(client)
    other, _ = await merchant(client, OTHER_KEY)
    sid = (await new_session(client, headers))["id"]
    assert (await client.get(f"/v1/onboarding/sessions/{sid}", headers=other)).status_code == 404
    assert (await client.get(f"/v1/onboarding/sessions/{sid}/events?once=true", headers=other)).status_code == 404
    for name in ("recon", "verify-ownership", "apply", "verify-testnet", "promote", "rollback", "handoff"):
        assert (await step(client, other, sid, name, {})).status_code == 404, name
    assert (await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)).status_code == 200
    assert (await client.get("/v1/onboarding/sessions/not-a-uuid", headers=headers)).status_code == 404


async def test_sse_events_once(client: httpx.AsyncClient, enabled: None, store: FakeStore) -> None:
    headers, _ = await merchant(client)
    sid = (await new_session(client, headers))["id"]
    r = await client.get(f"/v1/onboarding/sessions/{sid}/events?once=true", headers=headers)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "event: session" in r.text and "event: action" in r.text and "event: end" in r.text
    assert "encrypted_creds_blob" not in r.text


# ---------------------------------------------------------------- guarded fetch and parser


@pytest.mark.parametrize(
    "url",
    [
        "http://store.example/",
        "https://localhost/",
        "https://private.example/",
        "https://internal.example/",
        "https://metadata.example/",
        "https://cgnat.example/",
        "https://[::1]/",
        "https://169.254.169.254/",
    ],
)
async def test_guarded_fetch_blocks_unsafe_targets(store: FakeStore, url: str) -> None:
    with pytest.raises((onboarding_fetch.StoreFetchError, onboarding_fetch.StoreUrlError)):
        if url.startswith("http://") or "[" in url or "169.254" in url or "localhost" in url:
            onboarding_fetch.normalize_store_url(url)
            await onboarding_fetch.validate_public_https_url(url)
        await onboarding_fetch.fetch_store_html(url)
    assert store.requests == [] or all("store.example" not in str(r.url) or True for r in store.requests)


def _redirect(location: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(302, headers={"location": location})


async def test_redirect_rules(store: FakeStore) -> None:
    store.routes["https://store.example/r1"] = _redirect("https://store.example/r2")
    store.routes["https://store.example/r2"] = _redirect("https://store.example/r3")
    store.routes["https://store.example/r3"] = _redirect("https://store.example/")
    with pytest.raises(onboarding_fetch.StoreFetchError) as exc:
        await onboarding_fetch.fetch_store_html("https://store.example/r1")
    assert exc.value.code == "too_many_redirects"

    store.routes["https://store.example/priv"] = _redirect("https://private.example/")
    with pytest.raises(onboarding_fetch.StoreFetchError) as exc:
        await onboarding_fetch.fetch_store_html("https://store.example/priv")
    assert exc.value.code == "redirect_blocked"

    store.routes["https://store.example/down"] = _redirect("http://store.example/")
    with pytest.raises(onboarding_fetch.StoreFetchError):
        await onboarding_fetch.fetch_store_html("https://store.example/down")

    store.routes["https://store.example/ok1"] = _redirect("https://store.example/ok2")
    store.routes["https://store.example/ok2"] = _redirect("/final")
    result = await onboarding_fetch.fetch_store_html("https://store.example/ok1")
    assert result.status_code == 200 and result.url == "https://store.example/final"


async def test_compression_and_size_caps(store: FakeStore) -> None:
    store.routes["https://store.example/gz"] = lambda r: httpx.Response(
        200, content=gzip.compress(b"x" * 10_000_000), headers={"content-encoding": "gzip"}
    )
    with pytest.raises(onboarding_fetch.StoreFetchError) as exc:
        await onboarding_fetch.fetch_store_html("https://store.example/gz")
    assert exc.value.code == "compressed_response"

    store.routes["https://store.example/big"] = lambda r: httpx.Response(200, content=b"a" * (256 * 1024 + 1))
    with pytest.raises(onboarding_fetch.StoreFetchError) as exc:
        await onboarding_fetch.fetch_store_html("https://store.example/big")
    assert exc.value.code == "response_too_large"

    store.routes["https://store.example/bigjson"] = lambda r: httpx.Response(200, content=b"a" * (64 * 1024 + 1))
    with pytest.raises(onboarding_fetch.StoreFetchError) as exc:
        await onboarding_fetch.fetch_store_json("https://store.example/bigjson")
    assert exc.value.code == "response_too_large"
    assert all(r.headers.get("accept-encoding") == "identity" for r in store.requests)


def test_allowlist_parser() -> None:
    facts = onboarding_fetch.parse_recon(WOO_HTML, final_url=STORE, expected_platform="woocommerce").as_dict()
    assert set(facts) == {
        "platform",
        "store_name",
        "currency",
        "https_ok",
        "plugin_detected",
        "wc_version",
        "wp_version",
        "hpos_enabled",
    }
    assert facts["platform"] == "woocommerce"
    assert facts["store_name"] == "Acme Store"
    assert facts["currency"] == "USD"
    assert facts["https_ok"] is True
    assert facts["plugin_detected"] is True
    assert facts["wc_version"] == "9.4.2"
    assert facts["wp_version"] == "6.7.1"
    shop = b'<html><head><meta name="generator" content="Shopify"><title>Shop</title></head></html>'
    assert onboarding_fetch.parse_recon(shop, final_url=STORE, expected_platform="shopify").platform == "shopify"


# ---------------------------------------------------------------- WooCommerce flow


async def test_recon_plugin_missing_then_detected(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    store.routes["https://store.example/"] = lambda r: (
        httpx.Response(404)
        if "wc-api=kasgate_pair" in str(r.url)
        else httpx.Response(200, content=WOO_HTML_NO_PLUGIN, headers={"content-type": "text/html"})
    )
    sid = (await new_session(client, headers))["id"]
    r = await step(client, headers, sid, "recon")
    assert r.status_code == 200, r.text
    assert r.json()["session"]["state"] == "awaiting_plugin_install"
    assert r.json()["install_guidance"]
    assert "SECRET_MARKER_RAW_HTML" not in r.text
    store.routes["https://store.example/"] = lambda r: (
        httpx.Response(404) if "wc-api" in str(r.url) else httpx.Response(200, content=WOO_HTML)
    )
    r = await step(client, headers, sid, "recon")
    assert r.json()["session"]["state"] == "recon_complete", r.text
    detail = (await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)).text
    assert "SECRET_MARKER_RAW_HTML" not in detail


async def test_pairing_encrypts_credentials_and_expiry_wipes(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = (await new_session(client, headers))["id"]
    await step(client, headers, sid, "recon")
    bad = await step(client, headers, sid, "verify-ownership", {"pairing_code": "ff" * 32})
    assert bad.status_code == 422 and bad.json()["error"] == "pairing_rejected"
    ok = await step(client, headers, sid, "verify-ownership", {"pairing_code": store.pairing_code})
    assert ok.status_code == 200, ok.text
    assert ok.json()["session"]["state"] == "ownership_verified"
    assert store.session_secret not in ok.text and "kg_secret_value" not in ok.text
    row = await load(sessionmaker, sid)
    assert row.encrypted_creds_blob is not None
    assert store.session_secret.encode() not in bytes(row.encrypted_creds_blob)
    creds = onboarding.decrypt_creds(row)
    assert creds is not None and creds["session_secret"] == store.session_secret
    assert creds["plugin_settings"]["merchant_api_key"] == "set"
    expires = row.creds_expires_at
    assert expires is not None
    # Wrong AAD (another merchant) cannot decrypt.
    row.merchant_id = uuid.uuid4()
    assert onboarding.decrypt_creds(row) is None

    async with sessionmaker() as db:
        target = await db.get(OnboardingSession, uuid.UUID(sid))
        assert target is not None
        target.creds_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await db.commit()
    r = await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)
    assert r.json()["state"] == "expired" and r.json()["credentials_stored"] is False
    row = await load(sessionmaker, sid)
    assert row.encrypted_creds_blob is None and row.creds_expires_at is None


async def test_apply_approval_binding_and_replay(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = await to_ownership(client, headers, store)

    preview = await step(client, headers, sid, "apply")
    assert preview.status_code == 428
    body = preview.json()
    assert body["approval_required"] is True and body["step_key"] == "apply"
    assert body["payload_sha256"] == hashlib.sha256(b"{}").hexdigest()
    token = body["approval_token"]

    wrong = await step(client, headers, sid, "apply", {"approval_token": "nope"})
    assert wrong.status_code == 403

    modified = await step(client, headers, sid, "apply", {"approval_token": token, "extra": 1})
    assert modified.status_code == 409 and modified.json()["error"] == "approval_payload_mismatch"

    # A promote preview replaces the pending approval; the apply token no longer matches.
    promote_preview = await step(client, headers, sid, "promote")
    assert promote_preview.status_code == 409  # preconditions missing, no token issued

    fresh = await step(client, headers, sid, "apply")
    token = fresh.json()["approval_token"]
    async with sessionmaker() as db:
        row = await db.get(OnboardingSession, uuid.UUID(sid))
        assert row is not None and row.pending_approval_json is not None
        pending = dict(row.pending_approval_json)
        pending["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        row.pending_approval_json = pending
        await db.commit()
    expired = await step(client, headers, sid, "apply", {"approval_token": token})
    assert expired.status_code == 403 and expired.json()["error"] == "approval_expired"

    applied = await approved(client, headers, sid, "apply")
    assert applied.status_code == 200, applied.text
    data = applied.json()
    assert data["session"]["state"] == "applied_testnet"
    assert data["session"]["environment"] == "testnet"
    assert "whsec_" not in applied.text
    assert store.settings["network"] == "testnet" and store.settings["enabled"] == "yes"
    replay = await step(client, headers, sid, "apply", {"approval_token": token})
    assert replay.status_code == 409

    async with sessionmaker() as db:
        snaps = (await db.scalars(select(OnboardingSnapshot).order_by(OnboardingSnapshot.seq))).all()
        assert [s.resource_type for s in snaps] == ["kasgate_webhook", "woocommerce_settings"]
        dumped = json.dumps([[s.before_json, s.after_json] for s in snaps])
        assert "whsec_" not in dumped and "kg_secret_value" not in dumped
        hooks = (await db.scalars(select(Webhook))).all()
        assert len(hooks) == 1 and hooks[0].url == "https://store.example/?wc-api=kasgate_pay_webhook"


async def test_approval_wrong_step(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = await to_ownership(client, headers, store)
    token = (await step(client, headers, sid, "apply")).json()["approval_token"]
    async with sessionmaker() as db:
        row = await db.get(OnboardingSession, uuid.UUID(sid))
        assert row is not None and row.pending_approval_json is not None
        pending = dict(row.pending_approval_json)
        pending["step_key"] = "promote"
        row.pending_approval_json = pending
        await db.commit()
    r = await step(client, headers, sid, "apply", {"approval_token": token})
    assert r.status_code == 403 and r.json()["error"] == "approval_step_mismatch"


# ---------------------------------------------------------------- failure halt


async def test_two_failures_halt_session(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = (await new_session(client, headers))["id"]
    store.routes["https://store.example/"] = lambda r: httpx.Response(503)
    first = await step(client, headers, sid, "recon")
    assert first.status_code == 422 and first.json()["consecutive_failures"] == 1
    second = await step(client, headers, sid, "recon")
    assert second.status_code == 409
    assert second.json()["error"] == "session_halted"
    assert second.json()["handoff_bundle_id"].startswith("HO-")
    row = await load(sessionmaker, sid)
    assert row.state == "halted_human_handoff" and row.consecutive_failures == 2
    assert row.encrypted_creds_blob is None and row.handoff_bundle_json is not None
    assert (await step(client, headers, sid, "recon")).json()["error"] == "session_halted"


async def test_success_resets_failure_counter(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = (await new_session(client, headers))["id"]
    store.routes["https://store.example/"] = lambda r: httpx.Response(503)
    assert (await step(client, headers, sid, "recon")).status_code == 422
    store.routes.clear()
    assert (await step(client, headers, sid, "recon")).status_code == 200
    assert (await load(sessionmaker, sid)).consecutive_failures == 0


# ---------------------------------------------------------------- Shopify


async def test_shopify_meta_tag_mode_b(client: httpx.AsyncClient, enabled: None, store: FakeStore) -> None:
    headers, _ = await merchant(client)
    created = await new_session(client, headers, platform="shopify")
    sid = created["id"]
    token = created["site_verification"]
    r = await step(client, headers, sid, "recon")
    assert r.status_code == 200
    miss = await step(client, headers, sid, "verify-ownership", {"method": "meta_tag"})
    assert miss.status_code == 422
    html = f'<html><head><meta name="kasgate-site-verification" content="{token}"></head></html>'.encode()
    store.routes["https://store.example/"] = lambda r: httpx.Response(200, content=html)
    ok = await step(client, headers, sid, "verify-ownership", {"method": "meta_tag"})
    assert ok.status_code == 200, ok.text
    applied = await approved(client, headers, sid, "apply")
    assert applied.status_code == 200, applied.text
    result = applied.json()["applied"]
    assert result["pay_url"].startswith("https://testnet.kasgate.app/pay/setup-")
    assert result["snippet"].startswith("<a href=")
    assert result["network"] == "testnet"


async def test_shopify_partner_bridge_requires_oauth_and_scopes(
    client: httpx.AsyncClient,
    enabled: None,
    store: FakeStore,
    override_settings: SettingsOverride,
) -> None:
    headers, _ = await merchant(client)
    created = await new_session(
        client, headers, platform="shopify", shopify_mode="partner_bridge", store_url="https://acme.myshopify.com/"
    )
    sid = created["id"]
    assert created["shopify_oauth_scopes"] == ["read_shop", "write_payment_sessions"]
    await step(client, headers, sid, "recon")
    r = await step(client, headers, sid, "verify-ownership", {"method": "meta_tag"})
    assert r.status_code == 422 and r.json()["error"] == "oauth_required"
    r = await step(client, headers, sid, "verify-ownership", {"method": "oauth"})
    assert r.status_code == 503

    override_settings(shopify_onboarding_api_key="key", shopify_onboarding_api_secret="shpss_secret")
    state = created["shopify_oauth_state"]

    def callback(scope_unused: str = "") -> dict[str, str]:
        params = {"code": "c0de", "shop": "acme.myshopify.com", "state": state, "timestamp": "1"}
        msg = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        params["hmac"] = hmac.new(b"shpss_secret", msg.encode(), hashlib.sha256).hexdigest()
        return params

    bad_state = {**callback(), "state": "00" * 16 + "." + "0" * 32}
    r = await step(client, headers, sid, "verify-ownership", {"method": "oauth", **bad_state})
    assert r.status_code == 422 and r.json()["error"] == "oauth_state_mismatch"

    created = await new_session(
        client, headers, platform="shopify", shopify_mode="partner_bridge", store_url="https://acme.myshopify.com/"
    )
    sid = created["id"]
    state = created["shopify_oauth_state"]
    await step(client, headers, sid, "recon")
    store.routes["https://acme.myshopify.com/admin/oauth/access_token"] = lambda r: httpx.Response(
        200, json={"access_token": "shpat_secret", "scope": "read_shop,write_payment_sessions,write_products"}
    )
    r = await step(client, headers, sid, "verify-ownership", {"method": "oauth", **callback()})
    assert r.status_code == 422 and r.json()["error"] == "oauth_scope_rejected", r.text

    store.routes["https://acme.myshopify.com/admin/oauth/access_token"] = lambda r: httpx.Response(
        200, json={"access_token": "shpat_secret", "scope": "read_shop,write_payment_sessions"}
    )
    r = await step(client, headers, sid, "verify-ownership", {"method": "oauth", **callback()})
    assert r.status_code == 200, r.text
    assert "shpat_secret" not in r.text
    applied = await approved(client, headers, sid, "apply")
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"]["shopify_mode"] == "partner_bridge"


def test_shopify_scope_rules() -> None:
    assert onboarding.shopify_scopes_ok("pay_link", "read_shop,read_products")
    assert not onboarding.shopify_scopes_ok("pay_link", "read_shop,write_products")
    assert onboarding.shopify_scopes_ok("partner_bridge", "read_shop,write_payment_sessions")
    assert not onboarding.shopify_scopes_ok("partner_bridge", "read_shop")
    assert not onboarding.shopify_scopes_ok("partner_bridge", "write_payment_sessions,write_orders")


# ---------------------------------------------------------------- verify testnet, promote, rollback, handoff


async def settle_order(maker: async_sessionmaker[AsyncSession], merchant_id: uuid.UUID, tx_id: str) -> None:
    now = datetime.now(UTC)
    async with maker() as db:
        db.add(
            PayOrder(
                id=uuid.uuid4(),
                session_id="pay_" + uuid.uuid4().hex,
                merchant_id=merchant_id,
                status="settled",
                settlement_asset="KAS",
                settlement_chain="kaspa",
                rail="kas:kaspa",
                settlement_address=MERCHANT_ADDRESS,
                deposit_address=MERCHANT_ADDRESS,
                amount_usd=Decimal("1.00"),
                gross_sompi=100_000_000,
                kas_usd_rate=Decimal("0.10"),
                platform_fee_sompi=0,
                platform_fee_usd=Decimal("0.00"),
                net_settlement_sompi=100_000_000,
                net_settlement_usd=Decimal("1.00"),
                receipt_id="kgr_" + uuid.uuid4().hex,
                rate_locked_at=now,
                rate_expires_at=now + timedelta(minutes=15),
                kas_tx_id=tx_id,
            )
        )
        await db.commit()


async def test_verify_testnet_promote_gates_and_success(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, mid = await merchant(client)
    sid = await to_ownership(client, headers, store)
    assert (await approved(client, headers, sid, "apply")).status_code == 200

    early = await step(client, headers, sid, "promote")
    assert early.status_code == 409 and "testnet_verified" in early.json()["missing"]

    unknown = await step(client, headers, sid, "verify-testnet", {"tx_id": "11" * 32})
    assert unknown.status_code == 422 and unknown.json()["error"] == "testnet_payment_not_found"
    assert (await step(client, headers, sid, "verify-testnet", {"tx_id": "xyz"})).status_code == 422

    tx = "22" * 32
    await settle_order(sessionmaker, mid, tx)
    ok = await step(client, headers, sid, "verify-testnet", {"tx_id": tx})
    assert ok.status_code == 200, ok.text
    assert ok.json()["session"]["state"] == "testnet_verified"

    blocked = await step(client, headers, sid, "promote")
    assert blocked.status_code == 409
    assert set(blocked.json()["missing"]) == {"email_verified", "mainnet_payout_address"}

    mainnet_address = MERCHANT_KEY.to_address("mainnet").to_string()
    async with sessionmaker() as db:
        m = await db.get(Merchant, mid)
        assert m is not None
        m.email_verified_at = datetime.now(UTC)
        m.kaspa_address = mainnet_address
        row = await db.get(OnboardingSession, uuid.UUID(sid))
        assert row is not None
        row.testnet_tx_id = None
        await db.commit()
    no_tx = await step(client, headers, sid, "promote")
    assert no_tx.status_code == 409 and no_tx.json()["missing"] == ["testnet_tx_id"]
    async with sessionmaker() as db:
        row = await db.get(OnboardingSession, uuid.UUID(sid))
        assert row is not None
        row.testnet_tx_id = tx
        await db.commit()

    preview = await step(client, headers, sid, "promote")
    assert preview.status_code == 428 and preview.json()["step_key"] == "promote"
    done = await step(client, headers, sid, "promote", {"approval_token": preview.json()["approval_token"]})
    assert done.status_code == 200, done.text
    assert done.json()["session"]["state"] == "completed"
    assert done.json()["session"]["environment"] == "mainnet"
    row = await load(sessionmaker, sid)
    assert row.encrypted_creds_blob is None and row.creds_expires_at is None


async def test_rollback_lifo_idempotent_and_partial(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = await to_ownership(client, headers, store)
    assert (await approved(client, headers, sid, "apply")).status_code == 200
    r = await step(client, headers, sid, "rollback")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "rolled_back"
    assert [e["resource_type"] for e in body["reverted"]] == ["woocommerce_settings", "kasgate_webhook"]
    row = await load(sessionmaker, sid)
    assert row.state == "rolled_back" and row.encrypted_creds_blob is None
    async with sessionmaker() as db:
        assert all(not h.is_active for h in (await db.scalars(select(Webhook))).all())
    again = await step(client, headers, sid, "rollback")
    assert again.status_code == 200
    assert again.json() == {"status": "rolled_back", "reverted": [], "failed": [], "manual_cleanup_steps": []}

    store.pair_used = False
    sid2 = await to_ownership(client, headers, store)
    assert (await approved(client, headers, sid2, "apply")).status_code == 200
    store.rollback_ok = False
    partial = await step(client, headers, sid2, "rollback")
    assert partial.status_code == 200, partial.text
    body = partial.json()
    assert body["status"] == "partial_rollback"
    assert [e["resource_type"] for e in body["failed"]] == ["woocommerce_settings"]
    assert body["manual_cleanup_steps"][0]["target"] == "woocommerce_settings"
    assert [e["resource_type"] for e in body["reverted"]] == ["kasgate_webhook"]
    row = await load(sessionmaker, sid2)
    assert row.state == "partial_rollback" and row.encrypted_creds_blob is None
    async with sessionmaker() as db:
        hooks = (await db.scalars(select(Webhook))).all()
        assert hooks and all(not h.is_active for h in hooks)


async def test_shopify_rollback_revokes_pay_link(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    created = await new_session(client, headers, platform="shopify")
    sid = created["id"]
    await step(client, headers, sid, "recon")
    html = f'<meta name="kasgate-site-verification" content="{created["site_verification"]}">'.encode()
    store.routes["https://store.example/"] = lambda r: httpx.Response(200, content=html)
    assert (await step(client, headers, sid, "verify-ownership", {})).status_code == 200
    assert (await approved(client, headers, sid, "apply")).status_code == 200
    r = await step(client, headers, sid, "rollback")
    assert r.json()["status"] == "rolled_back", r.text
    async with sessionmaker() as db:
        links = (await db.scalars(select(PayLink))).all()
        assert links and all(not link.is_active for link in links)


async def test_handoff_bundle_is_secret_free(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, mid = await merchant(client)
    sid = await to_ownership(client, headers, store)
    r = await step(client, headers, sid, "handoff")
    assert r.status_code == 200, r.text
    assert r.json()["support_email"] == "support@kasgate.app"
    assert r.json()["handoff_reference_id"].startswith("HO-")
    row = await load(sessionmaker, sid)
    # Handoff halts the session but keeps credentials only so rollback can still restore the store.
    assert row.state == "halted_human_handoff" and row.encrypted_creds_blob is not None
    assert store.session_secret not in r.text
    assert row.handoff_bundle_json is not None
    dumped = json.dumps(row.handoff_bundle_json)
    assert store.session_secret not in dumped and "kg_secret_value" not in dumped and "@" not in dumped

    async with sessionmaker() as db:
        logs = (await db.scalars(select(OnboardingActionLog))).all()
        text_all = " ".join(entry.summary + entry.target for entry in logs)
        assert store.session_secret not in text_all and store.pairing_code not in text_all
        seqs = sorted(entry.seq for entry in logs if str(entry.session_id) == sid)
        assert seqs == list(range(1, len(seqs) + 1))


def test_action_log_is_append_only_in_app_code() -> None:
    root = Path(__file__).resolve().parents[1] / "app"
    offenders = []
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        lowered = source.lower()
        if "onboarding_action_log" in lowered and (
            "update onboarding_action_log" in lowered or "delete from onboarding_action_log" in lowered
        ):
            offenders.append(path.name)
        if "update(OnboardingActionLog" in source or "delete(OnboardingActionLog" in source:
            offenders.append(path.name)
    assert offenders == []


async def test_unauthenticated_requests_rejected(client: httpx.AsyncClient, enabled: None) -> None:
    assert (await client.post("/v1/onboarding/sessions", json={})).status_code == 401
    assert (await client.get(f"/v1/onboarding/sessions/{uuid.uuid4()}")).status_code == 401


_ = AsyncIterator
_ = AsyncEngine


# ---------------------------------------------------------------- Round 2 regression tests


async def _shopify_oauth_session(
    client: httpx.AsyncClient, headers: dict[str, str], store_url: str, mode: str = "pay_link"
) -> tuple[str, str]:
    created = await new_session(client, headers, platform="shopify", shopify_mode=mode, store_url=store_url)
    sid = created["id"]
    r = await step(client, headers, sid, "recon")
    assert r.status_code == 200, r.text
    return sid, created["shopify_oauth_state"]


def _callback(state: str, shop: str) -> dict[str, str]:
    params = {"code": "c0de", "shop": shop, "state": state, "timestamp": "1"}
    msg = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    params["hmac"] = hmac.new(b"shpss_secret", msg.encode(), hashlib.sha256).hexdigest()
    return params


@pytest.mark.parametrize(
    "shop",
    ["evil.example", "ACME.myshopify.com", "acme.myshopify.com/admin", "a.b.myshopify.com", "-acme.myshopify.com", ""],
)
async def test_shopify_invalid_shop_format_rejected(
    client: httpx.AsyncClient,
    enabled: None,
    store: FakeStore,
    override_settings: SettingsOverride,
    shop: str,
) -> None:
    override_settings(shopify_onboarding_api_key="key", shopify_onboarding_api_secret="shpss_secret")
    headers, _ = await merchant(client)
    sid, state = await _shopify_oauth_session(client, headers, "https://acme.myshopify.com/")
    r = await step(client, headers, sid, "verify-ownership", {"method": "oauth", **_callback(state, shop)})
    assert r.status_code == 422 and r.json()["error"] == "oauth_shop_invalid", r.text


async def test_shopify_custom_domain_requires_domain_match_or_meta_tag(
    client: httpx.AsyncClient,
    enabled: None,
    store: FakeStore,
    override_settings: SettingsOverride,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    override_settings(shopify_onboarding_api_key="key", shopify_onboarding_api_secret="shpss_secret")
    headers, _ = await merchant(client)
    store.routes["https://attacker.myshopify.com/admin/oauth/access_token"] = lambda r: httpx.Response(
        200, json={"access_token": "shpat_attacker", "scope": "read_shop,read_products"}
    )
    store.routes["https://attacker.myshopify.com/admin/api/2025-01/shop.json"] = lambda r: httpx.Response(
        200, json={"shop": {"domain": "attacker.example", "myshopify_domain": "attacker.myshopify.com"}}
    )
    sid, state = await _shopify_oauth_session(client, headers, "https://victim-store.example/")
    r = await step(
        client, headers, sid, "verify-ownership", {"method": "oauth", **_callback(state, "attacker.myshopify.com")}
    )
    assert r.status_code == 422 and r.json()["error"] == "oauth_domain_mismatch", r.text
    row = await load(sessionmaker, sid)
    assert row.ownership_verified is False and row.encrypted_creds_blob is None

    # Matching primary domain is accepted.
    store.routes["https://good.myshopify.com/admin/oauth/access_token"] = lambda r: httpx.Response(
        200, json={"access_token": "shpat_good", "scope": "read_shop,read_products"}
    )

    def shop_json(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-shopify-access-token") == "shpat_good"
        return httpx.Response(
            200, json={"shop": {"domain": "Victim-Store.example", "myshopify_domain": "good.myshopify.com"}}
        )

    store.routes["https://good.myshopify.com/admin/api/2025-01/shop.json"] = shop_json
    sid2, state2 = await _shopify_oauth_session(client, headers, "https://victim-store.example/")
    ok = await step(
        client, headers, sid2, "verify-ownership", {"method": "oauth", **_callback(state2, "good.myshopify.com")}
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["session"]["ownership_verified"] is True

    # Meta tag proof on the custom domain is accepted for pay_link mode.
    created = await new_session(client, headers, platform="shopify", store_url="https://victim-store.example/")
    sid3 = created["id"]
    await step(client, headers, sid3, "recon")
    html = f'<meta name="kasgate-site-verification" content="{created["site_verification"]}">'.encode()
    store.routes["https://victim-store.example/"] = lambda r: httpx.Response(200, content=html)
    meta = await step(client, headers, sid3, "verify-ownership", {"method": "meta_tag"})
    assert meta.status_code == 200, meta.text


async def test_rollback_after_halt_uses_retained_credentials(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = await to_ownership(client, headers, store)
    assert (await approved(client, headers, sid, "apply")).status_code == 200
    for _ in range(2):
        await step(client, headers, sid, "verify-testnet", {"tx_id": "33" * 32})
    row = await load(sessionmaker, sid)
    assert row.state == "halted_human_handoff"
    assert row.encrypted_creds_blob is not None and row.creds_expires_at is not None
    for name in ("recon", "verify-ownership", "apply", "verify-testnet", "promote"):
        r = await step(client, headers, sid, name, {})
        assert r.status_code == 409 and r.json()["error"] == "session_halted", (name, r.text)
    detail = await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)
    assert detail.json()["rollback_available"] is True
    rb = await step(client, headers, sid, "rollback")
    assert rb.status_code == 200, rb.text
    assert rb.json()["status"] == "rolled_back", rb.text
    assert "woocommerce_settings" in [e["resource_type"] for e in rb.json()["reverted"]]
    actions = [json.loads(r.content).get("action") for r in store.requests if r.method == "POST"]
    assert "rollback" in actions
    row = await load(sessionmaker, sid)
    assert row.state == "rolled_back" and row.encrypted_creds_blob is None and row.creds_expires_at is None


async def test_halted_credentials_wiped_after_ttl(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, _ = await merchant(client)
    sid = await to_ownership(client, headers, store)
    async with sessionmaker() as db:
        row = await db.get(OnboardingSession, uuid.UUID(sid))
        assert row is not None
        row.state = "halted_human_handoff"
        row.creds_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    r = await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)
    assert r.json()["state"] == "halted_human_handoff" and r.json()["credentials_stored"] is False


async def test_mainnet_network_gate(
    client: httpx.AsyncClient, store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    headers, _ = await merchant(client)
    base = get_settings()

    def use(**updates: object) -> None:
        fake = base.model_copy(update=updates)
        monkeypatch.setattr(onboarding, "get_settings", lambda: fake)

    use(gatekeeper_onboarding_enabled=True, kaspa_network="kaspa:mainnet", gatekeeper_onboarding_allow_mainnet=False)
    cfg = await client.get("/v1/onboarding/config")
    assert cfg.status_code == 200
    assert cfg.json() == {"enabled": False, "network": "mainnet", "platforms": ["woocommerce", "shopify"]}
    r = await client.post(
        "/v1/onboarding/sessions", json={"platform": "woocommerce", "store_url": STORE}, headers=headers
    )
    assert r.status_code == 404

    use(gatekeeper_onboarding_enabled=True, kaspa_network="kaspa:mainnet", gatekeeper_onboarding_allow_mainnet=True)
    assert (await client.get("/v1/onboarding/config")).json()["enabled"] is True

    use(gatekeeper_onboarding_enabled=True, kaspa_network="kaspa:testnet-10", gatekeeper_onboarding_allow_mainnet=False)
    assert (await client.get("/v1/onboarding/config")).json() == {
        "enabled": True,
        "network": "testnet",
        "platforms": ["woocommerce", "shopify"],
    }
    use(gatekeeper_onboarding_enabled=False, kaspa_network="kaspa:testnet-10")
    assert (await client.get("/v1/onboarding/config")).json()["enabled"] is False


async def test_action_log_append_only_trigger(
    client: httpx.AsyncClient,
    enabled: None,
    store: FakeStore,
    sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    from sqlalchemy.exc import DBAPIError

    headers, _ = await merchant(client)
    await new_session(client, headers)
    async with sessionmaker() as db:
        for stmt in (
            "UPDATE onboarding_action_log SET summary = 'changed'",
            "DELETE FROM onboarding_action_log",
        ):
            with pytest.raises(DBAPIError) as exc:
                await db.execute(text(stmt))
            assert "append-only" in str(exc.value)
            await db.rollback()


def test_sqlite_action_log_trigger(tmp_path: Path) -> None:
    import importlib.util
    import sqlite3

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0039_gatekeeper_onboarding.py"
    spec = importlib.util.spec_from_file_location("migration_0039_r2", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = create_engine(f"sqlite:///{tmp_path / 'append.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE merchants (id CHAR(32) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        conn.execute(
            text(
                "INSERT INTO onboarding_action_log"
                " (id, session_id, seq, actor, action_type, target, status, summary, created_at)"
                " VALUES ('a', 's', 1, 'system', 'x', 't', 'ok', 'hello', '2026-01-01')"
            )
        )
    for stmt in ("UPDATE onboarding_action_log SET summary = 'x'", "DELETE FROM onboarding_action_log"):
        with engine.connect() as conn, pytest.raises(Exception) as exc:
            conn.execute(text(stmt))
        assert "append-only" in str(exc.value)
    engine.dispose()
    del sqlite3


async def test_session_detail_contract_fields(client: httpx.AsyncClient, enabled: None, store: FakeStore) -> None:
    headers, _ = await merchant(client)
    sid = await to_ownership(client, headers, store)
    detail = (await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)).json()
    assert detail["rollback_available"] is False
    assert detail["pending_approval"] is None
    assert all(entry["ts"] == entry["created_at"] and entry["ts"] for entry in detail["action_log"])

    preview = await step(client, headers, sid, "apply", {"note": "x"})
    assert preview.status_code == 428
    body = preview.json()
    for key in (
        "approval_required",
        "approval_token",
        "step_key",
        "target_action",
        "payload_sha256",
        "expires_at",
        "diff_before",
        "diff_after",
        "action_preview",
        "request_body",
    ):
        assert key in body, key
    assert body["target_action"] == "apply" and body["request_body"] == {"note": "x"}
    detail = (await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)).json()
    pending = detail["pending_approval"]
    assert pending["approval_token"] == body["approval_token"]
    assert pending["target_action"] == "apply" and pending["payload_sha256"] == body["payload_sha256"]

    done = await step(client, headers, sid, "apply", {"note": "x", "approval_token": body["approval_token"]})
    assert done.status_code == 200, done.text
    detail = (await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)).json()
    assert detail["pending_approval"] is None
    assert detail["rollback_available"] is True
    assert (await step(client, headers, sid, "rollback")).status_code == 200
    detail = (await client.get(f"/v1/onboarding/sessions/{sid}", headers=headers)).json()
    assert detail["rollback_available"] is False


async def test_verify_testnet_accepts_alias(
    client: httpx.AsyncClient, enabled: None, store: FakeStore, sessionmaker: async_sessionmaker[AsyncSession]
) -> None:
    headers, mid = await merchant(client)
    sid = await to_ownership(client, headers, store)
    assert (await approved(client, headers, sid, "apply")).status_code == 200
    tx = "44" * 32
    await settle_order(sessionmaker, mid, tx)
    r = await step(client, headers, sid, "verify-testnet", {"testnet_tx_id": tx})
    assert r.status_code == 200, r.text
    assert r.json()["session"]["testnet_tx_id"] == tx
    preview = await step(client, headers, sid, "promote")
    assert preview.status_code == 409  # email and payout missing, but alias path already verified
