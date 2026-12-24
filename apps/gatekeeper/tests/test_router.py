"""Offline tests for the GateKeeper smart router: ranking, caps, spend-guard lifecycle, payment fallback, results."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from collections.abc import Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from gatekeeper.router import (
    NETWORK,
    Candidate,
    PaymentMode,
    PaymentNotSentError,
    PaymentSentError,
    PaymentTransport,
    RouteError,
    RouteRequest,
    RouteResult,
    SmartRouter,
    SpendDeniedError,
    SpendGuardProtocol,
    SpendReservationProtocol,
    TransportResponse,
    rank_candidates,
    validate_provider_url,
)

CAP = 1_000_000
BODY = json.dumps({"block_count": 42}).encode()


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def cand(url: str = "https://a.test", **overrides: Any) -> Candidate:
    fields: dict[str, Any] = {
        "provider_url": url,
        "kind": "paid_402",
        "healthy": True,
        "price_sompi": 100_000,
        "latency_ms": 50.0,
        "on_chain_available": True,
    }
    fields.update(overrides)
    return Candidate(**fields)


@dataclass(frozen=True)
class FakeReservation:
    reservation_id: str


@dataclass
class FakeGuard:
    """Same synchronous signature as gatekeeper.spend_guard.SpendGuard; records (amount, purpose, target)."""

    deny: bool = False
    next_id: int = 0
    reserved: dict[str, tuple[int, str, str]] = field(default_factory=dict)
    committed: list[tuple[int, str, str]] = field(default_factory=list)
    commit_kwargs: list[tuple[int | None, str | None]] = field(default_factory=list)
    released: list[tuple[int, str, str]] = field(default_factory=list)
    memos: list[str] = field(default_factory=list)

    def reserve(self, amount_sompi: int, *, memo: str = "") -> FakeReservation:
        if self.deny:
            raise RuntimeError("daily cap reached")
        self.next_id += 1
        purpose, _mode, target = memo.split(" ")
        self.memos.append(memo)
        reservation_id = f"r{self.next_id}"
        self.reserved[reservation_id] = (amount_sompi, purpose, target)
        return FakeReservation(reservation_id)

    def commit(self, reservation_id: str, *, actual_sompi: int | None = None, tx_id: str | None = None) -> None:
        self.committed.append(self.reserved.pop(reservation_id))
        self.commit_kwargs.append((actual_sompi, tx_id))

    def release(self, reservation_id: str) -> None:
        self.released.append(self.reserved.pop(reservation_id))


@dataclass
class FakeTransport:
    """Answers each call with the next behaviour: a TransportResponse or an exception to raise."""

    behaviours: list[TransportResponse | BaseException] = field(default_factory=list)
    calls: list[tuple[str, PaymentMode, int]] = field(default_factory=list)

    async def send(
        self, candidate: Candidate, mode: PaymentMode, amount_sompi: int, request: RouteRequest
    ) -> TransportResponse:
        self.calls.append((candidate.provider_url, mode, amount_sompi))
        behaviour = self.behaviours.pop(0) if self.behaviours else ok()
        if isinstance(behaviour, BaseException):
            raise behaviour
        return behaviour


def ok(body: bytes = BODY, content_type: str = "application/json", status: int = 200) -> TransportResponse:
    return TransportResponse(status_code=status, body=body, content_type=content_type)


def make_router(
    guard: FakeGuard | None = None, transport: FakeTransport | None = None, **kwargs: Any
) -> tuple[SmartRouter, FakeGuard, FakeTransport]:
    guard = guard or FakeGuard()
    transport = transport or FakeTransport()
    kwargs.setdefault("max_spend_per_call_sompi", CAP)
    return SmartRouter(guard, transport, **kwargs), guard, transport


# Ranking


def test_cheapest_candidate_wins() -> None:
    ranked = rank_candidates([cand("https://a.test", price_sompi=300), cand("https://b.test", price_sompi=200)], CAP)
    assert [c.provider_url for c in ranked] == ["https://b.test", "https://a.test"]


def test_latency_breaks_price_ties() -> None:
    ranked = rank_candidates(
        [cand("https://a.test", latency_ms=90.0), cand("https://b.test", latency_ms=10.0)],
        CAP,
    )
    assert [c.provider_url for c in ranked] == ["https://b.test", "https://a.test"]


def test_channel_availability_breaks_price_and_latency_ties() -> None:
    ranked = rank_candidates(
        [cand("https://a.test"), cand("https://b.test", channel_available=True)],
        CAP,
    )
    assert [c.provider_url for c in ranked] == ["https://b.test", "https://a.test"]


def test_url_is_the_last_tie_breaker_so_order_is_deterministic() -> None:
    ranked = rank_candidates([cand("https://b.test"), cand("https://a.test")], CAP)
    assert [c.provider_url for c in ranked] == ["https://a.test", "https://b.test"]


def test_sub_cent_channel_price_outranks_a_cheaper_on_chain_price() -> None:
    channel = cand(
        "https://relay.test", kind="kasrelay_node", price_sompi=500, channel_price_sompi=10, channel_available=True
    )
    ranked = rank_candidates([cand("https://a.test", price_sompi=100), channel], CAP)
    assert ranked[0].provider_url == "https://relay.test"


def test_channel_price_is_ignored_when_no_channel_is_available() -> None:
    idle = cand("https://relay.test", price_sompi=500, channel_price_sompi=10, channel_available=False)
    ranked = rank_candidates([cand("https://a.test", price_sompi=100), idle], CAP)
    assert ranked[0].provider_url == "https://a.test"


def test_route_pays_the_best_candidate() -> None:
    router, guard, transport = make_router()
    candidates = [cand("https://a.test", price_sompi=300), cand("https://b.test", price_sompi=200)]
    result = run(router.route(RouteRequest(), candidates))
    assert result.provider_url == "https://b.test"
    assert transport.calls == [("https://b.test", "on_chain", 200)]
    assert guard.committed == [(200, "gatekeeper_route", "https://b.test")]


# Health


def test_unhealthy_candidates_are_never_paid() -> None:
    router, _, transport = make_router()
    candidates = [cand("https://sick.test", healthy=False, price_sompi=1), cand("https://ok.test", price_sompi=900)]
    result = run(router.route(RouteRequest(), candidates))
    assert result.provider_url == "https://ok.test"
    assert all(url != "https://sick.test" for url, _, _ in transport.calls)


def test_all_unhealthy_fails_closed() -> None:
    router, guard, transport = make_router()
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(healthy=False), cand("https://b.test", healthy=False)]))
    assert caught.value.code == "no_healthy_candidates"
    assert transport.calls == [] and guard.reserved == {} and guard.committed == []


def test_no_candidates_fails_closed() -> None:
    router, _, transport = make_router()
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), []))
    assert caught.value.code == "no_candidates"
    assert transport.calls == []


def test_other_networks_are_rejected() -> None:
    router, _, transport = make_router()
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(network="kaspa:mainnet")]))
    assert caught.value.code == "wrong_network"
    assert transport.calls == []
    mixed = [cand("https://main.test", network="kaspa:mainnet", price_sompi=1), cand("https://tn10.test")]
    result = run(router.route(RouteRequest(), mixed))
    assert result.provider_url == "https://tn10.test"


# Caps


def test_over_cap_candidates_are_skipped() -> None:
    router, _, transport = make_router(max_spend_per_call_sompi=1_000)
    candidates = [
        cand("https://dear.test", price_sompi=5_000, latency_ms=1.0),
        cand("https://ok.test", price_sompi=900),
    ]
    result = run(router.route(RouteRequest(), candidates))
    assert result.provider_url == "https://ok.test"
    assert transport.calls == [("https://ok.test", "on_chain", 900)]


def test_all_over_cap_fails_closed() -> None:
    router, guard, transport = make_router(max_spend_per_call_sompi=1_000)
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(price_sompi=1_001), cand("https://b.test", price_sompi=2_000)]))
    assert caught.value.code == "over_cap"
    assert transport.calls == [] and guard.reserved == {}


def test_request_cap_only_lowers_the_router_cap() -> None:
    router, _, _ = make_router(max_spend_per_call_sompi=1_000)
    assert router.effective_cap(RouteRequest(max_spend_sompi=500)) == 500
    assert router.effective_cap(RouteRequest(max_spend_sompi=10**12)) == 1_000
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(max_spend_sompi=10**12), [cand(price_sompi=5_000)]))
    assert caught.value.code == "over_cap"


def test_over_cap_mode_is_skipped_but_a_cheaper_channel_is_used() -> None:
    router, _, transport = make_router(max_spend_per_call_sompi=100)
    relay = cand(
        "https://relay.test",
        kind="kasrelay_node",
        price_sompi=5_000,
        channel_price_sompi=50,
        channel_available=True,
        prepaid_available=True,
    )
    result = run(router.route(RouteRequest(), [relay]))
    assert (result.payment_mode, result.amount_sompi) == ("channel_voucher", 50)
    assert transport.calls == [("https://relay.test", "channel_voucher", 50)]


def test_channel_failure_does_not_fall_back_to_an_over_cap_mode() -> None:
    transport = FakeTransport([PaymentNotSentError("channel closed")])
    router, guard, _ = make_router(transport=transport, max_spend_per_call_sompi=100)
    relay = cand(
        "https://relay.test", price_sompi=5_000, channel_price_sompi=50, channel_available=True, prepaid_available=True
    )
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [relay]))
    assert caught.value.code == "all_attempts_failed"
    assert transport.calls == [("https://relay.test", "channel_voucher", 50)]
    assert guard.released == [(50, "gatekeeper_route", "https://relay.test")] and guard.reserved == {}


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "100"])
def test_router_cap_must_be_a_strict_positive_int(bad: Any) -> None:
    with pytest.raises(ValueError):
        SmartRouter(FakeGuard(), FakeTransport(), max_spend_per_call_sompi=bad)


def test_router_requires_protocol_implementations() -> None:
    assert isinstance(FakeGuard(), SpendGuardProtocol)
    assert isinstance(FakeReservation("r1"), SpendReservationProtocol)
    assert isinstance(FakeTransport(), PaymentTransport)
    with pytest.raises(TypeError):
        SmartRouter(object(), FakeTransport(), max_spend_per_call_sompi=CAP)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        SmartRouter(FakeGuard(), object(), max_spend_per_call_sompi=CAP)  # type: ignore[arg-type]


# Spend-guard lifecycle


def test_success_commits_exactly_once() -> None:
    router, guard, _ = make_router()
    request = RouteRequest(purpose="fee-estimate")
    run(router.route(request, [cand()]))
    assert guard.committed == [(100_000, "fee-estimate", "https://a.test")]
    assert guard.commit_kwargs == [(100_000, None)]
    assert guard.memos == ["fee-estimate on_chain https://a.test"]
    assert guard.released == [] and guard.reserved == {}


def test_commit_carries_the_transport_tx_id() -> None:
    tx_id = "ab" * 32
    transport = FakeTransport(
        [TransportResponse(status_code=200, body=b"{}", content_type="application/json", tx_id=tx_id)]
    )
    router, guard, _ = make_router(transport=transport)
    run(router.route(RouteRequest(), [cand()]))
    assert guard.commit_kwargs == [(100_000, tx_id)]


def test_paid_failure_commit_carries_a_valid_tx_id_only() -> None:
    transport = FakeTransport([PaymentSentError("timeout", tx_id="cd" * 32), PaymentSentError("x", tx_id="NOT-HEX")])
    router, guard, _ = make_router(transport=transport)
    for _ in range(2):
        with pytest.raises(RouteError):
            run(router.route(RouteRequest(), [cand()]))
    assert guard.commit_kwargs == [(100_000, "cd" * 32), (100_000, None)]


@pytest.mark.parametrize("tx_id", ["AB" * 32, "ab" * 31, "zz" * 32])
def test_transport_tx_id_is_strict(tx_id: str) -> None:
    with pytest.raises(ValidationError):
        TransportResponse(status_code=200, body=b"", tx_id=tx_id)


def test_reservation_without_an_id_is_a_denial() -> None:
    class NoIdGuard(FakeGuard):
        def reserve(self, amount_sompi: int, *, memo: str = "") -> FakeReservation:
            return FakeReservation("")

    router, _, transport = make_router(guard=NoIdGuard())
    with pytest.raises(SpendDeniedError) as caught:
        run(router.route(RouteRequest(), [cand()]))
    assert caught.value.code == "spend_guard_denied"
    assert transport.calls == []


@pytest.mark.parametrize("url_length", [40, 200, 1000])
def test_memo_never_exceeds_the_spend_guard_limit(url_length: int) -> None:
    router, guard, _ = make_router()
    url = "https://a.test/" + "x" * url_length
    run(router.route(RouteRequest(purpose="p" * 200), [cand(url, channel_available=True)]))
    memo = guard.memos[0]
    assert len(memo) <= 256
    assert memo.startswith("p" * 200 + " channel_voucher https://a.test/")


def test_long_memo_is_accepted_by_the_real_spend_guard(tmp_path: Path) -> None:
    spend_guard = pytest.importorskip("gatekeeper.spend_guard")
    guard = spend_guard.SpendGuard(tmp_path, max_per_call_sompi=200_000, max_daily_sompi=250_000)
    router = SmartRouter(guard, FakeTransport(), max_spend_per_call_sompi=CAP)
    url = "https://a.test/" + "x" * 400
    result = run(router.route(RouteRequest(purpose="p" * 200), [cand(url, channel_available=True)]))
    assert result.payment_mode == "channel_voucher"
    assert guard.get_spend_summary().today_spent_sompi == 100_000


def test_gatekeeper_spend_guard_plugs_in_without_an_adapter(tmp_path: Path) -> None:
    spend_guard = pytest.importorskip("gatekeeper.spend_guard")
    guard = spend_guard.SpendGuard(tmp_path, max_per_call_sompi=200_000, max_daily_sompi=250_000)
    assert isinstance(cast(object, guard), SpendGuardProtocol)
    transport = FakeTransport([PaymentNotSentError("channel closed"), ok()])
    router = SmartRouter(guard, transport, max_spend_per_call_sompi=CAP)
    result = run(router.route(RouteRequest(), [cand(channel_available=True), cand("https://b.test")]))
    assert result.payment_mode == "on_chain"
    summary = guard.get_spend_summary()
    assert summary.today_spent_sompi == 100_000
    with pytest.raises(SpendDeniedError):
        run(router.route(RouteRequest(), [cand(price_sompi=200_000)]))


def test_spend_guard_denial_stops_before_sending() -> None:
    router, guard, transport = make_router(guard=FakeGuard(deny=True))
    with pytest.raises(SpendDeniedError) as caught:
        run(router.route(RouteRequest(), [cand(), cand("https://b.test")]))
    assert caught.value.code == "spend_guard_denied"
    assert transport.calls == []
    assert guard.committed == [] and guard.released == []


def test_pre_send_failure_releases_and_falls_back() -> None:
    transport = FakeTransport([PaymentNotSentError("no utxos"), ok()])
    router, guard, _ = make_router(transport=transport)
    result = run(router.route(RouteRequest(), [cand("https://a.test"), cand("https://b.test")]))
    assert result.provider_url == "https://b.test"
    assert guard.released == [(100_000, "gatekeeper_route", "https://a.test")]
    assert guard.committed == [(100_000, "gatekeeper_route", "https://b.test")]
    assert guard.reserved == {}


def test_unexpected_transport_exception_releases_and_propagates() -> None:
    transport = FakeTransport([ConnectionError("connect refused")])
    router, guard, _ = make_router(transport=transport)
    with pytest.raises(ConnectionError):
        run(router.route(RouteRequest(), [cand(), cand("https://b.test")]))
    assert guard.released == [(100_000, "gatekeeper_route", "https://a.test")]
    assert guard.committed == [] and guard.reserved == {}
    assert len(transport.calls) == 1


def test_cancellation_releases_the_reservation() -> None:
    transport = FakeTransport([asyncio.CancelledError()])
    router, guard, _ = make_router(transport=transport)
    with pytest.raises(asyncio.CancelledError):
        run(router.route(RouteRequest(), [cand()]))
    assert guard.released == [(100_000, "gatekeeper_route", "https://a.test")] and guard.reserved == {}


def test_payment_sent_but_undelivered_commits_and_stops() -> None:
    transport = FakeTransport([PaymentSentError("upstream timeout after broadcast")])
    router, guard, _ = make_router(transport=transport)
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(), cand("https://b.test")]))
    assert caught.value.code == "delivery_failed"
    assert guard.committed == [(100_000, "gatekeeper_route", "https://a.test")]
    assert guard.released == [] and guard.reserved == {}
    assert len(transport.calls) == 1


def test_non_2xx_after_payment_commits_and_stops() -> None:
    transport = FakeTransport([ok(b"bad gateway", "text/plain", 502)])
    router, guard, _ = make_router(transport=transport)
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(), cand("https://b.test")]))
    assert caught.value.code == "delivery_failed"
    assert guard.committed == [(100_000, "gatekeeper_route", "https://a.test")]
    assert len(transport.calls) == 1


def test_circuit_breaker_opens_after_repeated_paid_failures() -> None:
    transport = FakeTransport([PaymentSentError("x"), PaymentSentError("y")])
    router, guard, _ = make_router(transport=transport, failure_threshold=2)
    for _ in range(2):
        with pytest.raises(RouteError):
            run(router.route(RouteRequest(), [cand()]))
    assert router.circuit_open
    with pytest.raises(SpendDeniedError) as caught:
        run(router.route(RouteRequest(), [cand()]))
    assert caught.value.code == "circuit_open"
    assert len(guard.committed) == 2 and len(transport.calls) == 2
    router.reset_circuit()
    assert run(router.route(RouteRequest(), [cand()])).amount_sompi == 100_000


def test_success_resets_the_failure_count() -> None:
    transport = FakeTransport([PaymentSentError("x"), ok(), PaymentSentError("y")])
    router, _, _ = make_router(transport=transport, failure_threshold=2)
    with pytest.raises(RouteError):
        run(router.route(RouteRequest(), [cand()]))
    run(router.route(RouteRequest(), [cand()]))
    with pytest.raises(RouteError):
        run(router.route(RouteRequest(), [cand()]))
    assert not router.circuit_open


def test_max_attempts_bounds_the_fallback_chain() -> None:
    transport = FakeTransport([PaymentNotSentError("a"), PaymentNotSentError("b"), ok()])
    router, guard, _ = make_router(transport=transport, max_attempts=2)
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(f"https://{n}.test") for n in "abc"]))
    assert caught.value.code == "attempts_exhausted"
    assert len(guard.released) == 2 and guard.reserved == {}


# Payment modes and fallback


def relay(**overrides: Any) -> Candidate:
    fields: dict[str, Any] = {
        "kind": "kasrelay_node",
        "price_sompi": 20_000_000,
        "channel_price_sompi": 1_000,
        "channel_available": True,
        "prepaid_available": True,
        "on_chain_available": True,
    }
    fields.update(overrides)
    return cand("https://relay.test", **fields)


def test_channel_voucher_is_preferred() -> None:
    router, guard, transport = make_router(max_spend_per_call_sompi=10**9)
    result = run(router.route(RouteRequest(), [relay()]))
    assert (result.payment_mode, result.amount_sompi) == ("channel_voucher", 1_000)
    assert guard.committed == [(1_000, "gatekeeper_route", "https://relay.test")]
    assert transport.calls == [("https://relay.test", "channel_voucher", 1_000)]


def test_channel_falls_back_to_prepaid() -> None:
    transport = FakeTransport([PaymentNotSentError("channel exhausted"), ok()])
    router, guard, _ = make_router(transport=transport, max_spend_per_call_sompi=10**9)
    result = run(router.route(RouteRequest(), [relay()]))
    assert (result.payment_mode, result.amount_sompi) == ("prepaid", 20_000_000)
    assert [mode for _, mode, _ in transport.calls] == ["channel_voucher", "prepaid"]
    assert guard.released == [(1_000, "gatekeeper_route", "https://relay.test")]
    assert guard.committed == [(20_000_000, "gatekeeper_route", "https://relay.test")]


def test_channel_and_prepaid_fall_back_to_on_chain() -> None:
    transport = FakeTransport([PaymentNotSentError("closed"), PaymentNotSentError("empty balance"), ok()])
    router, guard, _ = make_router(transport=transport, max_spend_per_call_sompi=10**9)
    result = run(router.route(RouteRequest(), [relay()]))
    assert result.payment_mode == "on_chain"
    assert [mode for _, mode, _ in transport.calls] == ["channel_voucher", "prepaid", "on_chain"]
    assert len(guard.released) == 2 and len(guard.committed) == 1 and guard.reserved == {}


def test_unavailable_channel_goes_straight_to_prepaid() -> None:
    router, _, transport = make_router(max_spend_per_call_sompi=10**9)
    result = run(router.route(RouteRequest(), [relay(channel_available=False)]))
    assert result.payment_mode == "prepaid"
    assert [mode for _, mode, _ in transport.calls] == ["prepaid"]


def test_channel_without_its_own_price_uses_the_list_price() -> None:
    router, _, _ = make_router(max_spend_per_call_sompi=10**9)
    result = run(router.route(RouteRequest(), [relay(channel_price_sompi=None)]))
    assert (result.payment_mode, result.amount_sompi) == ("channel_voucher", 20_000_000)


def test_on_chain_only_candidate() -> None:
    router, _, _ = make_router()
    result = run(router.route(RouteRequest(), [cand()]))
    assert result.payment_mode == "on_chain"


def test_candidate_without_any_mode_is_not_routable() -> None:
    router, _, transport = make_router()
    with pytest.raises(RouteError) as caught:
        run(router.route(RouteRequest(), [cand(on_chain_available=False)]))
    assert caught.value.code == "over_cap"
    assert transport.calls == []


def test_all_modes_exhausted_moves_to_the_next_candidate() -> None:
    transport = FakeTransport([PaymentNotSentError("a"), PaymentNotSentError("b"), PaymentNotSentError("c"), ok()])
    router, _, _ = make_router(transport=transport, max_spend_per_call_sompi=10**9)
    result = run(router.route(RouteRequest(), [relay(), cand("https://zz.test", price_sompi=30_000_000)]))
    assert result.provider_url == "https://zz.test"
    assert len(transport.calls) == 4


# RouteResult


def test_result_hash_and_json_data() -> None:
    router, _, _ = make_router(clock=iter([1.0, 1.25]).__next__)
    result = run(router.route(RouteRequest(), [cand()]))
    assert result.response_sha256 == hashlib.sha256(BODY).hexdigest()
    assert result.data == {"block_count": 42}
    assert result.latency_ms == 250.0
    assert set(RouteResult.model_fields) == {
        "provider_url",
        "payment_mode",
        "amount_sompi",
        "latency_ms",
        "response_sha256",
        "data",
        "covenant_vault_id",
        "covenant_sequence",
        "covenant_cumulative_settled_sompi",
    }


def test_result_text_and_invalid_json_fall_back_to_text() -> None:
    transport = FakeTransport([ok(b"plain", "text/plain"), ok(b"{not json", "application/json")])
    router, _, _ = make_router(transport=transport)
    assert run(router.route(RouteRequest(), [cand()])).data == "plain"
    broken = run(router.route(RouteRequest(), [cand()]))
    assert broken.data == "{not json"
    assert broken.response_sha256 == hashlib.sha256(b"{not json").hexdigest()


def test_clock_going_backwards_never_gives_negative_latency() -> None:
    router, _, _ = make_router(clock=iter([5.0, 4.0]).__next__)
    assert run(router.route(RouteRequest(), [cand()])).latency_ms == 0.0


def good_result(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "provider_url": "https://a.test",
        "payment_mode": "prepaid",
        "amount_sompi": 1,
        "latency_ms": 1.5,
        "response_sha256": "0" * 64,
        "data": None,
    }
    fields.update(overrides)
    return fields


@pytest.mark.parametrize(
    "overrides",
    [
        {"amount_sompi": True},
        {"amount_sompi": "1"},
        {"amount_sompi": 1.0},
        {"amount_sompi": -1},
        {"latency_ms": -0.1},
        {"latency_ms": math.inf},
        {"latency_ms": math.nan},
        {"latency_ms": "1"},
        {"payment_mode": "card"},
        {"response_sha256": "A" * 64},
        {"response_sha256": "0" * 63},
        {"response_sha256": "g" * 64},
        {"provider_url": "file:///etc/passwd"},
        {"provider_url": "ftp://a.test"},
        {"extra": 1},
    ],
)
def test_route_result_is_strict(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RouteResult(**good_result(**overrides))


def test_route_result_is_frozen() -> None:
    result = RouteResult(**good_result())
    with pytest.raises(ValidationError):
        result.amount_sompi = 2


# Input validation


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "gopher://a.test",
        "javascript:alert(1)",
        "https://",
        "https://user:pw@a.test",
        "https://a.test?x=1",
        "https://a.test#frag",
        "https://a.test:99999",
        " https://a.test",
        "https://a.test/\n",
        "",
    ],
)
def test_provider_urls_are_ssrf_safe(url: str) -> None:
    with pytest.raises(ValueError):
        validate_provider_url(url)
    with pytest.raises(ValidationError):
        cand(url)


def test_provider_url_is_normalised() -> None:
    assert validate_provider_url("https://a.test/v1/") == "https://a.test/v1"
    assert cand("http://127.0.0.1:8545/").provider_url == "http://127.0.0.1:8545"


@pytest.mark.parametrize(
    "overrides",
    [
        {"price_sompi": True},
        {"price_sompi": 0},
        {"price_sompi": "100"},
        {"channel_price_sompi": False},
        {"channel_price_sompi": 0},
        {"healthy": 1},
        {"latency_ms": -1.0},
        {"latency_ms": math.inf},
        {"kind": "mystery"},
        {"unknown": 1},
    ],
)
def test_candidate_is_strict(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        cand(**overrides)


@pytest.mark.parametrize(
    "fields",
    [
        {"method": "TRACE"},
        {"path": "https://evil.test/x"},
        {"path": "//evil.test"},
        {"path": "a/../b"},
        {"path": "a/%2e%2e/b"},
        {"path": "a\\b"},
        {"method": "GET", "body": "{}"},
        {"purpose": ""},
        {"purpose": "x" * 201},
        {"max_spend_sompi": True},
        {"max_spend_sompi": 0},
        {"extra": "field"},
    ],
)
def test_route_request_is_strict(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        RouteRequest(**fields)


def test_route_request_path_is_cleaned() -> None:
    assert RouteRequest(path="/v1//fees/?a=1").path == "v1/fees?a=1"
    assert RouteRequest(method="POST", body="{}").body == "{}"


def test_network_constant_is_testnet_10() -> None:
    assert NETWORK == "kaspa:testnet-10"
    assert cand().network == NETWORK
