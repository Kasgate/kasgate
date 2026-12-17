"""Unit tests for infra/ops/health_monitor.py (mocked HTTP; no network, no webhook is contacted)."""

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "infra" / "ops" / "health_monitor.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("kasgate_health_monitor", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


hm = _load()
GW = "http://127.0.0.1:18000"
WEB = "http://127.0.0.1:13000"
WEBHOOK = "https://alerts.example.invalid/hook/SECRET-TOKEN"

HEALTHY: dict[str, Any] = {
    "status": "ok",
    "network": "kaspa:mainnet",
    "database": True,
    "redis": True,
    "kaspa_rpc": True,
    "node_network_ok": True,
    "node_synced": True,
    "node_utxo_index": True,
}


class FakeHttp:
    def __init__(self, routes: dict[str, tuple[int, Any]] | None = None) -> None:
        self.routes: dict[str, tuple[int, Any]] = {
            f"{GW}/healthz": (200, HEALTHY),
            f"{GW}/v1/fees": (200, {"network": "kaspa:mainnet", "pay": {"fee_bps": 75}}),
            f"{WEB}/api/health": (200, {"status": "ok"}),
        }
        self.routes.update(routes or {})
        self.posts: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, timeout: float) -> tuple[int, bytes]:
        if url not in self.routes:
            raise ConnectionRefusedError(url)
        status, body = self.routes[url]
        if isinstance(body, Exception):
            raise body
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()

    def post(self, url: str, payload: dict[str, Any], timeout: float) -> int:
        self.posts.append((url, payload))
        return 204


def run(http: FakeHttp, tmp_path: Path, now: float = 1_000.0, **env: str) -> tuple[int, dict[str, Any]]:
    import io
    from contextlib import redirect_stdout

    out = io.StringIO()
    args = ["--gateway-url", GW, "--web-url", WEB, "--state-file", str(tmp_path / "state.json")]
    with redirect_stdout(out):
        code = hm.main(
            args, fetch=http.get, post=http.post, clock=lambda: now, env={"ALERT_WEBHOOK_URL": WEBHOOK, **env}
        )
    return code, json.loads(out.getvalue())


def test_healthy_exits_zero_and_sends_nothing(tmp_path: Path) -> None:
    http = FakeHttp()
    code, summary = run(http, tmp_path)
    assert code == 0 and summary["ok"] is True
    assert summary["checks"]["web_health"] is True and summary["checks"]["fees"] is True
    assert http.posts == []


def test_node_unsynced_alerts_and_exits_nonzero(tmp_path: Path) -> None:
    http = FakeHttp({f"{GW}/healthz": (200, {**HEALTHY, "status": "degraded", "node_synced": False})})
    code, summary = run(http, tmp_path)
    assert code == 1 and summary["action"] == "alert"
    failed = {f["check"] for f in summary["failures"]}
    assert {"healthz", "node_synced"} <= failed
    assert len(http.posts) == 1
    url, payload = http.posts[0]
    assert url == WEBHOOK
    assert "node_synced" in payload["text"] and payload["content"] == payload["text"]
    assert payload["status"] == "alert"


def test_gateway_5xx_alerts(tmp_path: Path) -> None:
    http = FakeHttp({f"{GW}/healthz": (502, b"bad gateway")})
    code, summary = run(http, tmp_path)
    assert code == 1 and summary["failures"][0] == {"check": "healthz", "detail": "HTTP 502"}
    assert len(http.posts) == 1


def test_unreachable_gateway_alerts(tmp_path: Path) -> None:
    http = FakeHttp({f"{GW}/healthz": (0, ConnectionRefusedError())})
    code, summary = run(http, tmp_path)
    assert code == 1 and "unreachable" in summary["failures"][0]["detail"]


def test_web_health_and_expected_network(tmp_path: Path) -> None:
    http = FakeHttp({f"{WEB}/api/health": (503, {})})
    assert run(http, tmp_path)[0] == 1
    code, summary = run(FakeHttp(), tmp_path / "n", MONITOR_EXPECT_NETWORK="kaspa:testnet-10")
    assert code == 1 and summary["failures"][0]["check"] == "network"


def test_repeat_alert_is_deduplicated_until_cooldown_then_recovery(tmp_path: Path) -> None:
    bad = FakeHttp({f"{GW}/healthz": (200, {**HEALTHY, "status": "degraded", "database": False})})
    assert run(bad, tmp_path, now=1_000.0)[0] == 1
    assert run(bad, tmp_path, now=1_120.0)[0] == 1  # same failure within the 1800 s cooldown
    assert len(bad.posts) == 1
    assert run(bad, tmp_path, now=1_000.0 + 1_801)[0] == 1  # cooldown elapsed: re-alert
    assert len(bad.posts) == 2
    good = FakeHttp()
    code, summary = run(good, tmp_path, now=5_000.0)
    assert code == 0 and summary["action"] == "recovered"
    assert good.posts[0][1]["status"] == "recovered"
    run(good, tmp_path, now=5_120.0)
    assert len(good.posts) == 1  # recovery is announced once


def test_changed_failure_set_alerts_immediately(tmp_path: Path) -> None:
    a = FakeHttp({f"{GW}/healthz": (200, {**HEALTHY, "status": "degraded", "database": False})})
    run(a, tmp_path, now=1_000.0)
    b = FakeHttp({f"{GW}/healthz": (200, {**HEALTHY, "status": "degraded", "redis": False})})
    b.posts = a.posts
    run(b, tmp_path, now=1_060.0)
    assert len(a.posts) == 2


def test_webhook_url_is_never_printed_or_stored(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    http = FakeHttp({f"{GW}/healthz": (500, b"")})
    run(http, tmp_path)
    assert "SECRET-TOKEN" not in capsys.readouterr().out
    assert "SECRET-TOKEN" not in (tmp_path / "state.json").read_text()


BAD_SECONDS = ["nan", "inf", "-inf", "Infinity", "abc", "", "1e999"]


def run_args(tmp_path: Path, extra: list[str], env: dict[str, str]) -> tuple[int, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout

    err = io.StringIO()
    args = ["--gateway-url", GW, "--state-file", str(tmp_path / "state.json"), *extra]
    http = FakeHttp()
    with redirect_stdout(io.StringIO()), redirect_stderr(err):
        code = hm.main(args, fetch=http.get, post=http.post, clock=lambda: 1.0, env=env)
    return code, err.getvalue()


SECRET_VALUE = "hunter2-not-a-number"


def test_invalid_timeout_and_cooldown_exit_2_without_echoing_the_value(tmp_path: Path) -> None:
    for flag in ("--timeout", "--cooldown"):
        for bad in [*BAD_SECONDS, SECRET_VALUE]:
            code, err = run_args(tmp_path, [flag, bad], {})
            assert code == 2, (flag, bad)
            assert SECRET_VALUE not in err and (bad == "" or bad not in err or bad in {"inf"})
    for bad in ["0", "-1", "-0.5"]:
        assert run_args(tmp_path, ["--timeout", bad], {})[0] == 2
    assert run_args(tmp_path, ["--cooldown", "-1"], {})[0] == 2
    for env in (
        {"MONITOR_TIMEOUT_SECONDS": "nan"},
        {"MONITOR_TIMEOUT_SECONDS": "inf"},
        {"MONITOR_COOLDOWN_SECONDS": "-inf"},
        {"MONITOR_COOLDOWN_SECONDS": SECRET_VALUE},
    ):
        code, err = run_args(tmp_path, [], env)
        assert code == 2 and SECRET_VALUE not in err


def test_valid_timeout_and_cooldown_accepted(tmp_path: Path) -> None:
    assert run_args(tmp_path, ["--timeout", "2.5", "--cooldown", "0"], {})[0] == 0
    assert run_args(tmp_path, [], {"MONITOR_TIMEOUT_SECONDS": "5", "MONITOR_COOLDOWN_SECONDS": "60"})[0] == 0


# ---------------------------------------------------------------- Kaspa RPC failover alerts

PRIMARY = "wss://primary.example.net/kaspa/mainnet/wrpc/borsh"
FALLBACK = "wss://fallback.example.org/kaspa/mainnet/wrpc/borsh"


def rpc_body(url: str, using: bool, count: int) -> dict[str, Any]:
    return {
        **HEALTHY,
        "rpc_configured_nodes": 3,
        "rpc_active_url": url,
        "rpc_using_fallback": using,
        "rpc_failover_count": count,
    }


def run_rpc(tmp_path: Path, body: dict[str, Any], *, webhook: str = WEBHOOK, status: int = 204) -> tuple[int, FakeHttp]:
    http = FakeHttp({f"{GW}/healthz": (200, body)})

    def post(url: str, payload: dict[str, Any], timeout: float) -> int:
        http.posts.append((url, payload))
        return status

    code = hm.main(
        ["--gateway-url", GW, "--state-file", str(tmp_path / "state.json")],
        fetch=http.get,
        post=post,
        clock=lambda: 1_000.0,
        env={"ALERT_WEBHOOK_URL": webhook} if webhook else {},
    )
    return code, http


def test_failover_alerts_immediately_even_when_healthz_is_ok(tmp_path: Path) -> None:
    code, http = run_rpc(tmp_path, rpc_body(PRIMARY, False, 0))
    assert code == 0 and http.posts == []  # first run on the primary: just recorded
    code, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))
    assert code == 0  # /healthz is "ok" on the fallback node
    assert len(http.posts) == 1
    payload = http.posts[0][1]
    assert payload["status"] == "failover"
    assert "failover #1" in payload["text"] and FALLBACK in payload["text"] and PRIMARY in payload["text"]
    # Same state again: no repeat.
    code, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))
    assert http.posts == []


def test_every_failover_count_increase_alerts_without_cooldown(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(PRIMARY, False, 0))
    for count, url, using in ((1, FALLBACK, True), (2, PRIMARY, False), (3, FALLBACK, True)):
        _, http = run_rpc(tmp_path, rpc_body(url, using, count))
        assert len(http.posts) == 1 and f"failover #{count}" in http.posts[0][1]["text"]


def test_first_run_already_on_a_fallback_alerts(tmp_path: Path) -> None:
    _, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))
    assert len(http.posts) == 1 and "fallback node" in http.posts[0][1]["text"]


def test_switch_to_fallback_after_a_gateway_restart_alerts(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(PRIMARY, False, 4))
    _, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))  # counter reset by a restart, but the node switched
    assert len(http.posts) == 1 and "restarted on the fallback" in http.posts[0][1]["text"]


def test_failback_to_primary_is_reported(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))
    _, http = run_rpc(tmp_path, rpc_body(PRIMARY, False, 1))
    assert len(http.posts) == 1 and "failed back to the primary" in http.posts[0][1]["text"]


def test_failed_failover_delivery_is_retried_next_run(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(PRIMARY, False, 0))
    _, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1), status=500)
    assert len(http.posts) == 1
    _, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))
    assert len(http.posts) == 1 and "failover #1" in http.posts[0][1]["text"]


def test_failover_and_failure_alert_are_both_sent(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(PRIMARY, False, 0))
    body = {**rpc_body(FALLBACK, True, 1), "status": "degraded", "node_synced": False}
    code, http = run_rpc(tmp_path, body)
    assert code == 1
    assert sorted(payload["status"] for _, payload in http.posts) == ["alert", "failover"]


def test_gateway_without_failover_fields_never_alerts_failover(tmp_path: Path) -> None:
    code, http = run_rpc(tmp_path, dict(HEALTHY))
    assert code == 0 and http.posts == []
    state = json.loads((tmp_path / "state.json").read_text())
    assert "rpc" not in state


def test_detect_failover_ignores_malformed_snapshots() -> None:
    assert hm.rpc_snapshot({"rpc_failover_count": "1", "rpc_using_fallback": True, "rpc_active_url": "x"}) is None
    assert hm.rpc_snapshot({"rpc_failover_count": True, "rpc_using_fallback": True, "rpc_active_url": "x"}) is None
    assert hm.detect_failover({"junk": 1}, None) is None
    current = hm.rpc_snapshot(rpc_body(PRIMARY, False, 0))
    assert current is not None and hm.detect_failover({"junk": 1}, current) is None


def test_restart_onto_the_same_fallback_with_lower_count_alerts(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(FALLBACK, True, 5))
    _, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 5))
    assert http.posts == []
    _, http = run_rpc(tmp_path, rpc_body(FALLBACK, True, 1))  # restarted, back on the same fallback
    assert len(http.posts) == 1 and "restarted on the fallback" in http.posts[0][1]["text"]


def test_restart_onto_the_primary_with_lower_count_does_not_alert(tmp_path: Path) -> None:
    run_rpc(tmp_path, rpc_body(PRIMARY, False, 5))
    _, http = run_rpc(tmp_path, rpc_body(PRIMARY, False, 0))
    assert http.posts == []
