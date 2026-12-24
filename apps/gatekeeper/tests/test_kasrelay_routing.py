"""Tests for GateKeeper reputation- and health-aware KasRelay node routing (Wave 4)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from gatekeeper.kasrelay_routing import (
    KasRelayRoutingPolicy,
    KasRelaySessionRouter,
    candidates_from_manifest,
    rank_kasrelay_candidates,
    score_kasrelay_candidate,
)
from gatekeeper.router import (
    NETWORK,
    Candidate,
    NodeSyncStatus,
    PaymentMode,
    PaymentNotSentError,
    PaymentSentError,
    RouteError,
    RouteRequest,
    SpendDeniedError,
    TransportResponse,
)


@dataclass
class _Res:
    reservation_id: str


class _MemorySpendGuard:
    def __init__(self, cap_sompi: int = 10_000_000_000) -> None:
        self.cap_sompi = cap_sompi
        self.reserved: dict[str, int] = {}
        self.committed: dict[str, int] = {}
        self._seq = 0

    @property
    def total_spent(self) -> int:
        return sum(self.committed.values())

    def reserve(self, amount_sompi: int, *, memo: str = "") -> _Res:
        if sum(self.reserved.values()) + sum(self.committed.values()) + amount_sompi > self.cap_sompi:
            raise RuntimeError("guard cap exceeded")
        self._seq += 1
        rid = f"res-{self._seq}"
        self.reserved[rid] = amount_sompi
        return _Res(reservation_id=rid)

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> object:
        amt = self.reserved.pop(reservation_id)
        self.committed[reservation_id] = amt if actual_sompi is None else actual_sompi
        return True

    def release(self, reservation_id: str) -> None:
        self.reserved.pop(reservation_id, None)


class _StubTransport:
    def __init__(self, delay: float = 0.0, fail_urls: set[str] | None = None, sent_fail: bool = False) -> None:
        self.delay = delay
        self.fail_urls = fail_urls or set()
        self.sent_fail = sent_fail
        self.calls: list[tuple[str, PaymentMode, int]] = []

    async def send(
        self, candidate: Candidate, mode: PaymentMode, amount_sompi: int, request: RouteRequest
    ) -> TransportResponse:
        self.calls.append((candidate.provider_url, mode, amount_sompi))
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if candidate.provider_url in self.fail_urls:
            raise PaymentNotSentError("node declined")
        if self.sent_fail:
            raise PaymentSentError("timeout after payment", tx_id="a" * 64)
        return TransportResponse(
            status_code=200,
            body=b'{"isSynced":true}',
            content_type="application/json",
            tx_id="b" * 64,
        )


def _node(
    slug: str,
    *,
    price: int = 100_000_000,
    latency_ms: float = 50.0,
    sync_status: NodeSyncStatus = "Synced",
    uptime_24h: float = 0.99,
    reputation_score: float = 90.0,
    healthy: bool = True,
    network: str = NETWORK,
    channel: bool = False,
) -> Candidate:
    return Candidate(
        provider_url=f"https://gw.kasgate.app/p/{slug}",
        kind="kasrelay_node",
        network=network,
        healthy=healthy,
        price_sompi=price,
        latency_ms=latency_ms,
        channel_available=channel,
        prepaid_available=True,
        on_chain_available=True,
        slug=slug,
        sync_status=sync_status,
        uptime_24h=uptime_24h,
        reputation_score=reputation_score,
    )


def test_rank_prefers_synced_excludes_down_and_deprioritizes_syncing() -> None:
    down = _node("node-down", sync_status="Down", reputation_score=100.0, uptime_24h=1.0, latency_ms=5.0)
    syncing = _node("node-syncing", sync_status="Syncing", reputation_score=99.0, uptime_24h=0.99, latency_ms=10.0)
    synced_low = _node("node-synced-low", sync_status="Synced", reputation_score=60.0, uptime_24h=0.90, latency_ms=80.0)
    synced_best = _node(
        "node-synced-best", sync_status="Synced", reputation_score=95.0, uptime_24h=0.995, latency_ms=25.0
    )

    ranked = rank_kasrelay_candidates([down, syncing, synced_low, synced_best], cap_sompi=500_000_000)
    assert [c.slug for c in ranked] == ["node-synced-best", "node-synced-low", "node-syncing"]

    # Disallowing Syncing drops node-syncing completely
    strict_policy = KasRelayRoutingPolicy(allow_syncing=False)
    strict_ranked = rank_kasrelay_candidates(
        [down, syncing, synced_low, synced_best], cap_sompi=500_000_000, policy=strict_policy
    )
    assert [c.slug for c in strict_ranked] == ["node-synced-best", "node-synced-low"]


def test_rank_weighs_reputation_uptime_and_latency() -> None:
    high_rep = _node("high-rep", reputation_score=96.0, uptime_24h=0.99, latency_ms=40.0)
    low_rep_fast = _node("low-rep", reputation_score=40.0, uptime_24h=0.70, latency_ms=10.0)
    high_rep_slow = _node("high-rep-slow", reputation_score=96.0, uptime_24h=0.99, latency_ms=800.0)

    ranked = rank_kasrelay_candidates([low_rep_fast, high_rep_slow, high_rep], cap_sompi=500_000_000)
    assert [c.slug for c in ranked] == ["high-rep", "high-rep-slow", "low-rep"]
    assert score_kasrelay_candidate(high_rep, 100_000_000) < score_kasrelay_candidate(high_rep_slow, 100_000_000)


def test_allowlist_and_reputation_uptime_floors_enforced() -> None:
    a = _node("alpha", reputation_score=85.0, uptime_24h=0.95)
    b = _node("beta", reputation_score=95.0, uptime_24h=0.99)
    c = _node("gamma", reputation_score=50.0, uptime_24h=0.80)

    by_slug = KasRelayRoutingPolicy(allowed_slugs=("alpha", "gamma"), min_reputation_score=70.0, min_uptime_24h=0.90)
    ranked = rank_kasrelay_candidates([a, b, c], cap_sompi=500_000_000, policy=by_slug)
    assert [n.slug for n in ranked] == ["alpha"]

    by_url = KasRelayRoutingPolicy(allowed_nodes=(b.provider_url,))
    ranked_url = rank_kasrelay_candidates([a, b, c], cap_sompi=500_000_000, policy=by_url)
    assert [n.slug for n in ranked_url] == ["beta"]


def test_candidates_from_manifest_parses_well_known_kasrelay_json() -> None:
    manifest = {
        "schema_version": "kasrelay-manifest-v1",
        "network": NETWORK,
        "nodes": [
            {
                "slug": "tn10-node-1",
                "proxy_url": "https://gw-testnet.kasgate.app/p/tn10-node-1",
                "price_sompi": 100_000_000,
                "channel_price_sompi": 50_000_000,
                "payment_modes": ["channel_voucher", "prepaid", "on_chain"],
                "health": {"status": "Synced", "latency_ms": 32, "uptime_24h": 0.995},
                "reputation": {"score": 92},
            },
            {
                "slug": "tn10-node-down",
                "proxy_url": "https://gw-testnet.kasgate.app/p/tn10-node-down",
                "price_sompi": 100_000_000,
                "payment_modes": ["prepaid", "on_chain"],
                "health": {"status": "Down", "latency_ms": None, "uptime_24h": 0.1},
                "reputation": {"score": 20},
            },
        ],
    }
    parsed = candidates_from_manifest(manifest)
    assert len(parsed) == 2
    ranked = rank_kasrelay_candidates(parsed, cap_sompi=200_000_000)
    assert [c.slug for c in ranked] == ["tn10-node-1"]
    assert ranked[0].channel_available is True
    assert ranked[0].reputation_score == 92.0


async def test_session_router_parallel_load_never_exceeds_session_cap() -> None:
    """Under 20 concurrent calls with a 500M sompi session cap and 100M sompi/call, exactly 5 succeed."""
    guard = _MemorySpendGuard()
    transport = _StubTransport(delay=0.01)
    policy = KasRelayRoutingPolicy(
        allowed_slugs=("node-a", "node-b"),
        max_call_sompi=150_000_000,
        max_session_sompi=500_000_000,
    )
    router = KasRelaySessionRouter(
        guard,
        transport,
        max_spend_per_call_sompi=200_000_000,
        policy=policy,
    )
    candidates = [
        _node("node-a", price=100_000_000, reputation_score=95.0),
        _node("node-b", price=100_000_000, reputation_score=80.0),
        _node("node-disallowed", price=50_000_000, reputation_score=100.0),
    ]
    req = RouteRequest(method="GET", path="v1/info", purpose="kasrelay_info")

    results = await asyncio.gather(*(router.route(req, candidates) for _ in range(20)), return_exceptions=True)
    ok = [r for r in results if not isinstance(r, BaseException)]
    denied = [r for r in results if isinstance(r, (SpendDeniedError, RouteError))]

    assert len(ok) == 5
    assert len(denied) == 15
    assert router.session_committed_sompi == 500_000_000
    assert router.session_reserved_sompi == 0
    assert guard.total_spent == 500_000_000
    # Non-allowlisted node was NEVER contacted
    assert all("node-disallowed" not in url for url, _, _ in transport.calls)


async def test_session_router_fallback_on_payment_not_sent_and_commit_on_payment_sent() -> None:
    guard = _MemorySpendGuard()
    n1 = _node("primary", price=100_000_000, reputation_score=95.0)
    n2 = _node("backup", price=100_000_000, reputation_score=80.0)
    transport = _StubTransport(fail_urls={n1.provider_url})
    router = KasRelaySessionRouter(
        guard,
        transport,
        max_spend_per_call_sompi=200_000_000,
        policy=KasRelayRoutingPolicy(max_session_sompi=300_000_000),
    )
    res = await router.route(RouteRequest(path="v1/info"), [n1, n2])
    assert res.provider_url == n2.provider_url
    assert router.session_committed_sompi == 100_000_000
    assert router.session_reserved_sompi == 0

    # PaymentSentError commits reservation and does not pay a second node
    transport2 = _StubTransport(sent_fail=True)
    router2 = KasRelaySessionRouter(guard, transport2, max_spend_per_call_sompi=200_000_000)
    with pytest.raises(RouteError, match="delivery_failed"):
        await router2.route(RouteRequest(path="v1/info"), [n1, n2])
    assert len(transport2.calls) == 1
    assert router2.session_committed_sompi == 100_000_000
    assert router2.session_reserved_sompi == 0


# ---------------------------------------------------------------- Round 2 (LOW-2): malformed manifest entries


def _manifest_node(**overrides: object) -> dict[str, object]:
    node: dict[str, object] = {
        "slug": "good-node",
        "proxy_url": "https://gw-testnet.kasgate.app/p/good-node",
        "price_sompi": 100_000_000,
        "payment_modes": ["prepaid", "on_chain"],
        "health": {"status": "Synced", "latency_ms": 20, "uptime_24h": 0.99},
        "reputation": {"score": 90},
    }
    node.update(overrides)
    return node


def test_manifest_skips_boolean_numeric_fields() -> None:
    manifest = {"network": NETWORK, "nodes": [_manifest_node(price_sompi=True), _manifest_node(slug="ok")]}
    parsed = candidates_from_manifest(manifest)
    assert [c.slug for c in parsed] == ["ok"]

    parsed = candidates_from_manifest(
        {
            "network": NETWORK,
            "nodes": [
                _manifest_node(
                    channel_price_sompi=True,
                    health={"status": "Synced", "latency_ms": True, "uptime_24h": True},
                    reputation={"score": False},
                )
            ],
        }
    )
    assert len(parsed) == 1
    assert parsed[0].channel_price_sompi is None
    assert parsed[0].latency_ms == 500.0
    assert parsed[0].uptime_24h is None
    assert parsed[0].reputation_score is None


def test_manifest_rejects_non_list_or_non_string_payment_modes() -> None:
    manifest = {
        "network": NETWORK,
        "nodes": [
            _manifest_node(slug="str-modes", payment_modes="prepaid"),
            _manifest_node(slug="dict-modes", payment_modes={"prepaid": True}),
            _manifest_node(slug="mixed-modes", payment_modes=["prepaid", 1]),
            _manifest_node(slug="tuple-modes", payment_modes=("prepaid",)),
            _manifest_node(slug="no-modes", payment_modes=None),
        ],
    }
    parsed = candidates_from_manifest(manifest)
    assert [c.slug for c in parsed] == ["tuple-modes", "no-modes"]
    assert parsed[0].prepaid_available is True


def test_manifest_skips_invalid_candidate_without_crashing() -> None:
    manifest = {
        "network": NETWORK,
        "nodes": [
            _manifest_node(slug="bad-url", proxy_url="not a url"),
            _manifest_node(slug="bad-uptime", health={"status": "Synced", "uptime_24h": 7.5}),
            _manifest_node(slug="bad-score", reputation={"score": 250}),
            _manifest_node(slug="nan-latency", health={"status": "Synced", "latency_ms": float("nan")}),
            "not-a-node",
            _manifest_node(slug="ok"),
        ],
    }
    parsed = candidates_from_manifest(manifest)
    assert "ok" in [c.slug for c in parsed]
    assert "bad-url" not in [c.slug for c in parsed]
