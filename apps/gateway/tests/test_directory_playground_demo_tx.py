"""Dynamic, verified Testnet 10 transaction defaults for the directory playground."""

import asyncio
import copy
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import directory_playground as playground
from app.config import get_settings
from app.models import Endpoint
from tests.test_directory_playground_trial import call, seed

STATIC = "8fef557fe91e58dc50046b195f599526d1073a16b341edb216494f4f8515e6e8"
MAINNET = "1bdc4a9324110c99b88fc9e94cebbb0a994494c1b8d9bfb8928264b824af54b8"
NEWEST = "a1" * 32
OLDER = "b2" * 32
SLUGS = ("kaspa-tx", "kaspa-tx-decode", "kcc20-decode")
FIXTURE = Path(__file__).parent / "fixtures" / "kusdt" / "transfer_varying_sompi_8fef557f.json"


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    clock = [1000.0]
    monkeypatch.setattr(playground, "_demo_tx_cache", playground._DemoTxCache())
    monkeypatch.setattr(playground, "_demo_clock", lambda: clock[0])
    yield clock


def transfer(tx_id: str, block_time: int) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())
    data = copy.deepcopy(data)
    data["transaction_id"] = tx_id
    data["block_time"] = block_time
    return data


class Indexer:
    def __init__(self) -> None:
        self.history = [transfer(OLDER, 100), transfer(NEWEST, 200)]
        self.requests: list[httpx.Request] = []
        self.missing: set[str] = set()
        self.fail = False

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        await asyncio.sleep(0)
        assert request.url.host == "api-tn10.kaspa.org"
        if self.fail:
            raise httpx.ConnectError("unavailable", request=request)
        if request.url.path.endswith("/full-transactions"):
            assert int(request.url.params["limit"]) <= 500
            return httpx.Response(200, json=self.history)
        tx_id = request.url.path.rsplit("/", 1)[-1]
        for item in self.history:
            if item["transaction_id"] == tx_id and tx_id not in self.missing:
                return httpx.Response(200, json=item)
        return httpx.Response(404, json={"detail": "Transaction not found"})


def settings(network: str = "kaspa:testnet-10") -> Any:
    return get_settings().model_copy(update={"kaspa_network": network})


def expected(slug: str, tx_id: str) -> dict[str, str]:
    return {"txid" if slug == "kaspa-tx" else "tx_id": tx_id}


async def test_success_is_cached_and_shared_by_concurrent_requests(reset_cache: list[float]) -> None:
    indexer = Indexer()
    async with httpx.AsyncClient(transport=httpx.MockTransport(indexer)) as client:
        results = await asyncio.gather(*(playground.resolve_demo_query_for(slug, settings(), client) for slug in SLUGS))
        assert results == [expected(slug, NEWEST) for slug in SLUGS]
        assert len(indexer.requests) == 2
        reset_cache[0] += playground.DEMO_TX_CACHE_TTL_SECONDS - 1
        assert await playground.resolve_demo_query_for("kaspa-tx", settings(), client) == {"txid": NEWEST}
        assert len(indexer.requests) == 2

        reset_cache[0] += 1
        indexer.history = [transfer("c3" * 32, 300)]
        assert await playground.resolve_demo_query_for("kaspa-tx", settings(), client) == {"txid": "c3" * 32}
        assert len(indexer.requests) == 4


async def test_indexer_failure_falls_back_to_static(reset_cache: list[float]) -> None:
    indexer = Indexer()
    indexer.fail = True
    async with httpx.AsyncClient(transport=httpx.MockTransport(indexer)) as client:
        assert await playground.resolve_demo_query_for("kcc20-decode", settings(), client) == {"tx_id": STATIC}
        assert len(indexer.requests) == 1
        indexer.fail = False
        reset_cache[0] += playground.DEMO_TX_FAILURE_TTL_SECONDS
        assert await playground.resolve_demo_query_for("kcc20-decode", settings(), client) == {"tx_id": NEWEST}


@pytest.mark.parametrize("all_missing", [False, True])
async def test_missing_candidate_uses_next_or_static(all_missing: bool) -> None:
    indexer = Indexer()
    indexer.missing = {NEWEST, OLDER} if all_missing else {NEWEST}
    async with httpx.AsyncClient(transport=httpx.MockTransport(indexer)) as client:
        result = await playground.resolve_demo_query_for("kaspa-tx-decode", settings(), client)
    assert result == {"tx_id": STATIC if all_missing else OLDER}
    checked = [r.url.path.rsplit("/", 1)[-1] for r in indexer.requests[1:]]
    assert checked == [NEWEST, OLDER]


async def test_unaccepted_and_non_transfer_candidates_are_skipped() -> None:
    indexer = Indexer()
    indexer.history[1]["is_accepted"] = False
    indexer.history[0]["inputs"] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(indexer)) as client:
        result = await playground.resolve_demo_query_for("kaspa-tx", settings(), client)
    assert result == {"txid": STATIC}
    assert [r.url.path.rsplit("/", 1)[-1] for r in indexer.requests[1:]] == [OLDER]


async def test_mainnet_and_other_feeds_do_not_look_up_transactions() -> None:
    def forbidden(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected lookup: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as client:
        main = settings("kaspa:mainnet")
        for slug in SLUGS:
            assert await playground.resolve_demo_query_for(slug, main, client) == expected(slug, MAINNET)
        assert await playground.resolve_demo_query_for("weather", settings(), client) == {"city": "Hanoi"}
    assert playground._demo_tx_cache.tx_id is None


@pytest.mark.parametrize("network", ["kaspa:testnet-10", "kaspa:mainnet"])
async def test_playground_trials_share_the_network_transaction(
    client: httpx.AsyncClient,
    app: FastAPI,
    sessionmaker: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    network: str,
) -> None:
    from app.deps import get_http_client

    config = get_settings()
    monkeypatch.setattr(config, "kaspa_network", network)
    base = config.public_base_url.rstrip("/")
    indexer = Indexer()
    forwarded: list[tuple[str, str]] = []

    def feed(request: httpx.Request) -> httpx.Response:
        slug = request.url.path.rsplit("/", 1)[-1]
        forwarded.append((slug, request.url.params["txid" if slug == "kaspa-tx" else "tx_id"]))
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(
        playground,
        "build_self_feed_client",
        lambda port, timeout: httpx.AsyncClient(transport=httpx.MockTransport(feed), follow_redirects=False),
    )
    await seed(sessionmaker, slug=SLUGS[0], upstream_url=f"{base}/internal/feeds/{SLUGS[0]}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(indexer)) as lookup:
        previous = app.dependency_overrides.get(get_http_client)
        app.dependency_overrides[get_http_client] = lambda: lookup
        try:
            for slug in SLUGS:
                async with sessionmaker() as session:
                    await session.execute(
                        update(Endpoint)
                        .where(Endpoint.slug.in_(SLUGS))
                        .values(slug=slug, upstream_url=f"{base}/internal/feeds/{slug}")
                    )
                    await session.commit()
                response = await call(client, slug, body={})
                assert response.status_code == 200, response.text
                assert response.json()["upstream_status"] == 200
            custom = await call(client, SLUGS[-1], body={"query": {"tx_id": "d4" * 32}})
            assert custom.status_code == 200
        finally:
            if previous is None:
                app.dependency_overrides.pop(get_http_client, None)
            else:
                app.dependency_overrides[get_http_client] = previous

    tx_id = NEWEST if network == "kaspa:testnet-10" else MAINNET
    assert forwarded[:3] == [(slug, tx_id) for slug in SLUGS]
    assert forwarded[3] == (SLUGS[-1], "d4" * 32)
    assert len(indexer.requests) == (2 if network == "kaspa:testnet-10" else 0)
