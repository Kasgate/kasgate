#!/usr/bin/env python3
"""KasGate health monitor (stdlib only): checks the gateway and web app, alerts a webhook on failure.

    python3 infra/ops/health_monitor.py [--gateway-url URL] [--web-url URL] [--state-file PATH] [--cooldown SECONDS]

Environment (command-line flags win):
  MONITOR_GATEWAY_URL       gateway base URL (default http://127.0.0.1:8000)
  MONITOR_WEB_URL           web app base URL for /api/health (default: not checked)
  MONITOR_EXPECT_NETWORK    optional: require /healthz "network" to equal this (e.g. kaspa:mainnet)
  ALERT_WEBHOOK_URL         optional: receives one JSON POST per alert (generic JSON, Discord and Slack compatible)
  MONITOR_STATE_FILE        deduplication state (default: <tmp>/kasgate-health-monitor.state.json)
  MONITOR_COOLDOWN_SECONDS  re-alert interval while the same failure persists (default 1800)
  MONITOR_TIMEOUT_SECONDS   per-request timeout (default 10)

Checks: GET /healthz (HTTP 200 and status "ok"), and inside it database, redis, kaspa_rpc, node_synced and
node_network_ok all true; optional GET <web>/api/health; GET /v1/fees (HTTP 200 and a fee schedule);
optional swap circuit breaker state when /v1/pay/stablecoin/config reports one (circuit_open /
circuit_breaker_open / circuit_breaker / providers[].circuit_open); absent means "not reported", not a failure.

Exit codes: 0 healthy, 1 unhealthy (alert sent or suppressed by the cooldown), 2 usage / configuration error.
The webhook URL is never printed or written to the state file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

USER_AGENT = "kasgate-health-monitor/1"
DEFAULT_GATEWAY_URL = "http://127.0.0.1:8000"
MAX_BODY_BYTES = 1_000_000

Fetch = Callable[[str, float], "tuple[int, bytes]"]
Post = Callable[[str, Mapping[str, Any], float], int]


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Report:
    checks: list[Check] = field(default_factory=list)

    @property
    def failures(self) -> list[Check]:
        return [check for check in self.checks if not check.ok]

    @property
    def ok(self) -> bool:
        return not self.failures

    def fingerprint(self) -> str:
        return ",".join(sorted(check.name for check in self.failures))


def http_get(url: str, timeout: float) -> tuple[int, bytes]:
    """GET `url`; returns (status, body). HTTP error statuses are returned, network errors raise OSError."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), bytes(response.read(MAX_BODY_BYTES))
    except urllib.error.HTTPError as exc:
        return int(exc.code), bytes(exc.read(MAX_BODY_BYTES))


def http_post_json(url: str, payload: Mapping[str, Any], timeout: float) -> int:
    data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _json(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _get_json(fetch: Fetch, url: str, timeout: float) -> tuple[int | None, Any, str]:
    try:
        status, body = fetch(url, timeout)
    except (OSError, ValueError) as exc:
        return None, None, f"unreachable: {type(exc).__name__}"
    return status, _json(body), ""


def check_healthz(fetch: Fetch, gateway: str, timeout: float, expect_network: str | None) -> list[Check]:
    status, data, error = _get_json(fetch, f"{gateway}/healthz", timeout)
    if status is None:
        return [Check("healthz", False, error)]
    if status != 200:
        return [Check("healthz", False, f"HTTP {status}")]
    if not isinstance(data, dict):
        return [Check("healthz", False, "response is not a JSON object")]
    checks = [Check("healthz", data.get("status") == "ok", f"status={data.get('status')!r}")]
    for key in ("database", "redis", "kaspa_rpc", "node_synced", "node_network_ok"):
        value = data.get(key)
        checks.append(Check(key, value is True, f"{key}={value!r}"))
    if "node_utxo_index" in data:
        value = data.get("node_utxo_index")
        checks.append(Check("node_utxo_index", value is True, f"node_utxo_index={value!r}"))
    if expect_network:
        network = data.get("network")
        checks.append(Check("network", network == expect_network, f"network={network!r}, expected {expect_network!r}"))
    return checks


def check_web(fetch: Fetch, web: str, timeout: float) -> Check:
    status, data, error = _get_json(fetch, f"{web}/api/health", timeout)
    if status is None:
        return Check("web_health", False, error)
    ok = status == 200 and isinstance(data, dict) and data.get("status") == "ok"
    return Check("web_health", ok, f"HTTP {status}")


def check_fees(fetch: Fetch, gateway: str, timeout: float) -> Check:
    status, data, error = _get_json(fetch, f"{gateway}/v1/fees", timeout)
    if status is None:
        return Check("fees", False, error)
    ok = status == 200 and isinstance(data, dict) and isinstance(data.get("pay"), dict)
    return Check("fees", ok, f"HTTP {status}")


def _circuit_open(data: Mapping[str, Any]) -> bool | None:
    """True / False when the payload reports a swap circuit breaker state, None when it reports none."""
    for key in ("circuit_open", "circuit_breaker_open"):
        if isinstance(data.get(key), bool):
            return bool(data[key])
    breaker = data.get("circuit_breaker")
    if isinstance(breaker, str):
        return breaker.lower() in {"open", "tripped"}
    if isinstance(breaker, dict) and isinstance(breaker.get("open"), bool):
        return bool(breaker["open"])
    providers = data.get("providers")
    if isinstance(providers, list):
        states = [p.get("circuit_open") for p in providers if isinstance(p, dict) and "circuit_open" in p]
        if states:
            return all(state is True for state in states)
    return None


def check_swap_circuit(fetch: Fetch, gateway: str, timeout: float) -> Check | None:
    status, data, _error = _get_json(fetch, f"{gateway}/v1/pay/stablecoin/config", timeout)
    if status != 200 or not isinstance(data, dict):
        return None  # stablecoin settlement not served here: nothing to check
    state = _circuit_open(data)
    if state is None:
        return None
    return Check("swap_circuit_breaker", not state, "open" if state else "closed")


def run_checks(
    fetch: Fetch,
    gateway: str,
    web: str | None,
    timeout: float,
    expect_network: str | None = None,
) -> Report:
    gateway = gateway.rstrip("/")
    report = Report(check_healthz(fetch, gateway, timeout, expect_network))
    if web:
        report.checks.append(check_web(fetch, web.rstrip("/"), timeout))
    report.checks.append(check_fees(fetch, gateway, timeout))
    circuit = check_swap_circuit(fetch, gateway, timeout)
    if circuit is not None:
        report.checks.append(circuit)
    return report


def alert_payload(report: Report, gateway: str, recovered: bool, now: float) -> dict[str, Any]:
    if recovered:
        text = f"KasGate monitor: RECOVERED ({gateway}) - all checks healthy"
    else:
        failed = "; ".join(f"{c.name}: {c.detail}" for c in report.failures)
        text = f"KasGate monitor: ALERT ({gateway}) - {failed}"
    return {
        "text": text,  # Slack incoming webhooks and generic consumers
        "content": text,  # Discord webhooks
        "service": "kasgate",
        "status": "recovered" if recovered else "alert",
        "gateway": gateway,
        "checked_at": int(now),
        "failures": [{"check": c.name, "detail": c.detail} for c in report.failures],
    }


def load_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: str, state: Mapping[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".kasgate-monitor-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def decide_alert(
    report: Report, state: Mapping[str, Any], now: float, cooldown: float
) -> tuple[str | None, dict[str, Any]]:
    """Return (action, new_state); action is "alert", "recovered" or None (nothing to send)."""
    was_failing = bool(state.get("failing"))
    if report.ok:
        return ("recovered" if was_failing else None), {"failing": False}
    fingerprint = report.fingerprint()
    last_sent = state.get("last_alert_at")
    same = was_failing and state.get("fingerprint") == fingerprint
    if same and isinstance(last_sent, int | float) and now - float(last_sent) < cooldown:
        return None, dict(state)
    return "alert", {"failing": True, "fingerprint": fingerprint, "last_alert_at": now}


def main(
    argv: list[str] | None = None,
    *,
    fetch: Fetch = http_get,
    post: Post = http_post_json,
    clock: Callable[[], float] = time.time,
    env: Mapping[str, str] | None = None,
) -> int:
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description="KasGate health monitor")
    parser.add_argument("--gateway-url", default=env.get("MONITOR_GATEWAY_URL", DEFAULT_GATEWAY_URL))
    parser.add_argument("--web-url", default=env.get("MONITOR_WEB_URL") or None)
    parser.add_argument("--expect-network", default=env.get("MONITOR_EXPECT_NETWORK") or None)
    parser.add_argument(
        "--state-file",
        default=env.get("MONITOR_STATE_FILE")
        or os.path.join(tempfile.gettempdir(), "kasgate-health-monitor.state.json"),
    )
    parser.add_argument("--cooldown", type=float, default=float(env.get("MONITOR_COOLDOWN_SECONDS", "1800")))
    parser.add_argument("--timeout", type=float, default=float(env.get("MONITOR_TIMEOUT_SECONDS", "10")))
    parser.add_argument("--no-recovery-alert", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    if args.cooldown < 0 or args.timeout <= 0:
        print("health_monitor: --cooldown must be >= 0 and --timeout > 0", file=sys.stderr)
        return 2

    report = run_checks(fetch, args.gateway_url, args.web_url, args.timeout, args.expect_network)
    now = clock()
    state = load_state(args.state_file)
    action, new_state = decide_alert(report, state, now, args.cooldown)
    if action == "recovered" and args.no_recovery_alert:
        action = None

    webhook = env.get("ALERT_WEBHOOK_URL", "").strip()
    sent = "none"
    if action is not None and webhook:
        try:
            status = post(webhook, alert_payload(report, args.gateway_url, action == "recovered", now), args.timeout)
            sent = f"HTTP {status}"
            if status >= 300 and action == "alert":
                new_state = dict(state)  # delivery failed: retry on the next run
        except (OSError, ValueError) as exc:
            sent = f"failed ({type(exc).__name__})"
            if action == "alert":
                new_state = dict(state)
    elif action is not None:
        sent = "no ALERT_WEBHOOK_URL"
    try:
        save_state(args.state_file, new_state)
    except OSError as exc:
        print(f"health_monitor: cannot write state file ({type(exc).__name__})", file=sys.stderr)

    summary = {
        "ok": report.ok,
        "action": action,
        "alert": sent if action is not None else None,
        "checks": {c.name: c.ok for c in report.checks},
        "failures": [{"check": c.name, "detail": c.detail} for c in report.failures],
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
