"""Run the Kaspa L1 registration CLI against the real gateway app in process."""

import asyncio
import json
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import get_settings
from app.feeds import FEED_AUTH_HEADER
from app.models import Endpoint
from app.security import decrypt_headers
from tests.conftest import Seed
from tests.test_kaspa_l1_feeds import FEED_SECRET, SAMPLE_ADDR, _load_reg_script

SLUGS = {"kaspa-utxos", "kaspa-tx-decode", "kcc20-decode", "kaspa-address-txs", "kaspa-address-tx-count"}
NEW_SLUGS = ("kaspa-address-txs", "kaspa-address-tx-count")


async def test_registration_flow_is_idempotent_and_never_prints_secrets(
    client: httpx.AsyncClient,
    seeded: Seed,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    override_settings: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    override_settings(feed_secret=FEED_SECRET, kaspa_network="kaspa:testnet-10")
    settings = get_settings()
    base = settings.public_base_url.rstrip("/")
    mod = _load_reg_script()
    loop = asyncio.get_running_loop()
    calls: list[tuple[str, int]] = []
    invalid_method: str | None = None

    async def send(method: str, url: str, api_key: str, payload: dict[str, Any] | None) -> tuple[int, Any]:
        body = None if payload is None else dict(payload)
        if method == invalid_method and body is not None:
            body["name"] = ""
        response = await client.request(
            method, urlsplit(url).path, headers={"Authorization": f"Bearer {api_key}"}, json=body
        )
        calls.append((method, response.status_code))
        data: Any = response.json() if response.content else None
        if method == invalid_method and isinstance(data, dict):
            data = dict(data)
            data["message"] = f"echo {FEED_SECRET} {api_key}"
        return response.status_code, data

    def bridge(method: str, url: str, api_key: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        future = asyncio.run_coroutine_threadsafe(send(method, url, api_key, payload), loop)
        return future.result(timeout=30)

    monkeypatch.setitem(mod.register_kaspa_l1_apis.__kwdefaults__, "http_fn", bridge)
    monkeypatch.setenv("KASGATE_API_KEY", seeded.api_key)
    monkeypatch.setenv("FEED_SECRET", FEED_SECRET)
    argv = ["--gateway-url", base, "--network", "kaspa:testnet-10"]

    async def run_cli(extra: list[str] | None = None) -> int:
        result = await asyncio.to_thread(mod.main, [*argv, *(extra or [])])
        assert isinstance(result, int)
        return result

    async def stored() -> dict[str, Endpoint]:
        async with sessionmaker() as db:
            rows = (
                await db.execute(
                    select(Endpoint).where(Endpoint.merchant_id == seeded.merchant_id, Endpoint.slug.in_(SLUGS))
                )
            ).scalars()
            return {row.slug: row for row in rows}

    assert await run_cli() == 0
    first_output = capsys.readouterr()
    first = json.loads(first_output.out)
    assert {item["slug"] for item in first} == SLUGS
    assert all(item["action"] == "created" for item in first)

    created = await stored()
    assert set(created) == SLUGS
    ids = {slug: row.id for slug, row in created.items()}
    for spec in mod.KASPA_L1_API_SPECS:
        row = created[spec.slug]
        assert row.name == spec.title
        assert row.pricing_mode == "flat"
        assert row.price_sompi == 60_000_000
        assert row.upstream_url == f"{base}{spec.internal_path}"
        assert decrypt_headers(row.upstream_headers_encrypted) == {FEED_AUTH_HEADER: FEED_SECRET}

    for slug in NEW_SLUGS:
        public = await client.get(f"/p/{slug}", params={"address": SAMPLE_ADDR})
        assert public.status_code != 404, public.text
        assert public.status_code in (200, 402), public.text

    async with sessionmaker.begin() as db:
        row = (await db.execute(select(Endpoint).where(Endpoint.id == ids["kaspa-utxos"]))).scalar_one()
        row.name = "Outdated name"

    rotated = FEED_SECRET + "-rotated"
    monkeypatch.setenv("FEED_SECRET", rotated)
    assert await run_cli() == 0
    second_output = capsys.readouterr()
    second = json.loads(second_output.out)
    assert {item["slug"] for item in second} == SLUGS
    assert all(item["action"] == "updated" for item in second)
    updated = await stored()
    assert {slug: row.id for slug, row in updated.items()} == ids
    assert updated["kaspa-utxos"].name == "Kaspa Address UTXO Inspector"
    assert all(
        decrypt_headers(row.upstream_headers_encrypted) == {FEED_AUTH_HEADER: rotated} for row in updated.values()
    )
    async with sessionmaker() as db:
        all_slugs = list((await db.execute(select(Endpoint.slug).where(Endpoint.slug.in_(SLUGS)))).scalars())
    assert len(all_slugs) == len(SLUGS)

    monkeypatch.setenv("FEED_SECRET", FEED_SECRET)
    # Mainnet mode updates the other listings and leaves the testnet-only one unchanged.
    calls.clear()
    assert await run_cli(["--network", "kaspa:mainnet"]) == 0
    mainnet_output = capsys.readouterr()
    actions = {item["slug"]: item["action"] for item in json.loads(mainnet_output.out)}
    assert actions["kcc20-decode"] == "skipped_network"
    assert [status for method, status in calls if method == "PATCH"] == [200, 200, 200, 200]
    assert decrypt_headers((await stored())["kcc20-decode"].upstream_headers_encrypted) == {FEED_AUTH_HEADER: rotated}

    errors: list[str] = []
    invalid_method = "PATCH"
    assert await run_cli() == 1
    failed_patch = capsys.readouterr()
    assert "HTTP 422" in failed_patch.err
    errors.append(failed_patch.out + failed_patch.err)

    async with sessionmaker.begin() as db:
        row = (await db.execute(select(Endpoint).where(Endpoint.id == ids["kaspa-address-txs"]))).scalar_one()
        await db.delete(row)
    invalid_method = "POST"
    assert await run_cli() == 1
    failed_post = capsys.readouterr()
    assert "HTTP 422" in failed_post.err
    assert "kaspa-address-txs" in failed_post.err
    assert ("POST", 422) in calls
    errors.append(failed_post.out + failed_post.err)

    combined = (
        first_output.out
        + first_output.err
        + second_output.out
        + second_output.err
        + mainnet_output.out
        + mainnet_output.err
        + "".join(errors)
    )
    for secret in (FEED_SECRET, rotated, seeded.api_key):
        assert secret not in combined
