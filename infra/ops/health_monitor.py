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

Kaspa RPC failover: /healthz also reports rpc_active_url, rpc_using_fallback and rpc_failover_count (pinned primary +
fallback nodes). Every run compares them with the state file and sends a "failover" alert IMMEDIATELY (no cooldown)
whenever rpc_failover_count increases, the active node switches (to a fallback, or back to the primary), or the first
run finds the gateway already on a fallback, even when /healthz itself is "ok" on the fallback node.

Exit codes: 0 healthy, 1 unhealthy (alert sent or suppressed by the cooldown), 2 usage / configuration error.
The webhook URL is never printed or written to the state file.
"""

from __future__ import annotations

import argparse
import json
import math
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
    rpc: dict[str, Any] | None = None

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
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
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


def check_healthz(
    fetch: Fetch, gateway: str, timeout: float, expect_network: str | None
) -> list[Check]:
    return healthz_report(fetch, gateway, timeout, expect_network)[0]


def rpc_snapshot(data: Any) -> dict[str, Any] | None:
    """The failover fields of a /healthz body, or None when the gateway does not report them (or malformed)."""
    if not isinstance(data, dict):
        return None
    count = data.get("rpc_failover_count")
    using = data.get("rpc_using_fallback")
    url = data.get("rpc_active_url")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return None
    if not isinstance(using, bool) or not (url is None or isinstance(url, str)):
        return None
    return {"rpc_active_url": url, "rpc_using_fallback": using, "rpc_failover_count": count}


def detect_failover(
    previous: Any, current: Mapping[str, Any] | None
) -> str | None:
    """A human-readable failover event between two rpc snapshots, or None when nothing changed."""
    if current is None:
        return None
    url = current["rpc_active_url"]
    using = current["rpc_using_fallback"]
    where = f"{'fallback' if using else 'primary'} node {url}"
    prev = rpc_snapshot(previous)
    if prev is None:
        return f"gateway is running on the {where}" if using else None
    count, prev_count = current["rpc_failover_count"], prev["rpc_failover_count"]
    if count > prev_count:
        return f"failover #{count}: now on the {where} (was {prev['rpc_active_url']})"
    if count < prev_count and using:
        # The counter only grows, so a lower count means the gateway restarted, and it came back on a fallback.
        return f"gateway restarted on the {where} (failover count {prev_count} -> {count})"
    if url != prev["rpc_active_url"]:
        if using:
            return f"switched to the {where} (was {prev['rpc_active_url']})"
        return f"failed back to the {where} (was {prev['rpc_active_url']})"
    if using and not prev["rpc_using_fallback"]:
        return f"gateway is running on the {where}"
    return None


def failover_payload(message: str, gateway: str, now: float) -> dict[str, Any]:
    text = f"KasGate monitor: RPC FAILOVER ({gateway}) - {message}"
    return {
        "text": text,
        "content": text,
        "service": "kasgate",
        "status": "failover",
        "gateway": gateway,
        "checked_at": int(now),
        "failures": [{"check": "rpc_failover", "detail": message}],
    }


def healthz_report(
    fetch: Fetch, gateway: str, timeout: float, expect_network: str | None
) -> tuple[list[Check], dict[str, Any] | None]:
    """The /healthz checks and the parsed body (None when it could not be read as a JSON object)."""
    status, data, error = _get_json(fetch, f"{gateway}/healthz", timeout)
    if status is None:
        return [Check("healthz", False, error)], None
    if status != 200:
        return [Check("healthz", False, f"HTTP {status}")], data if isinstance(data, dict) else None
    if not isinstance(data, dict):
        return [Check("healthz", False, "response is not a JSON object")], None
    checks = [
        Check("healthz", data.get("status") == "ok", f"status={data.get('status')!r}")
    ]
    for key in ("database", "redis", "kaspa_rpc", "node_synced", "node_network_ok"):
        value = data.get(key)
        checks.append(Check(key, value is True, f"{key}={value!r}"))
    if "node_utxo_index" in data:
        value = data.get("node_utxo_index")
        checks.append(
            Check("node_utxo_index", value is True, f"node_utxo_index={value!r}")
        )
    if expect_network:
        network = data.get("network")
        checks.append(
            Check(
                "network",
                network == expect_network,
                f"network={network!r}, expected {expect_network!r}",
            )
        )
    return checks, data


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


def run_checks(
    fetch: Fetch,
    gateway: str,
    web: str | None,
    timeout: float,
    expect_network: str | None = None,
) -> Report:
    gateway = gateway.rstrip("/")
    checks, data = healthz_report(fetch, gateway, timeout, expect_network)
    report = Report(checks, rpc_snapshot(data))
    if web:
        report.checks.append(check_web(fetch, web.rstrip("/"), timeout))
    report.checks.append(check_fees(fetch, gateway, timeout))
    return report


def alert_payload(
    report: Report, gateway: str, recovered: bool, now: float
) -> dict[str, Any]:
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
    if (
        same
        and isinstance(last_sent, int | float)
        and now - float(last_sent) < cooldown
    ):
        return None, dict(state)
    return "alert", {"failing": True, "fingerprint": fingerprint, "last_alert_at": now}


def parse_seconds(
    raw: object, *, minimum: float, exclusive: bool = False
) -> float | None:
    """Parse a seconds value; None unless it is a finite number >= minimum (> minimum when exclusive)."""
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    if value < minimum or (exclusive and value == minimum):
        return None
    return value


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
    parser.add_argument(
        "--gateway-url", default=env.get("MONITOR_GATEWAY_URL", DEFAULT_GATEWAY_URL)
    )
    parser.add_argument("--web-url", default=env.get("MONITOR_WEB_URL") or None)
    parser.add_argument(
        "--expect-network", default=env.get("MONITOR_EXPECT_NETWORK") or None
    )
    parser.add_argument(
        "--state-file",
        default=env.get("MONITOR_STATE_FILE")
        or os.path.join(tempfile.gettempdir(), "kasgate-health-monitor.state.json"),
    )
    parser.add_argument(
        "--cooldown", default=env.get("MONITOR_COOLDOWN_SECONDS", "1800")
    )
    parser.add_argument("--timeout", default=env.get("MONITOR_TIMEOUT_SECONDS", "10"))
    parser.add_argument("--no-recovery-alert", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    cooldown = parse_seconds(args.cooldown, minimum=0.0)
    timeout = parse_seconds(args.timeout, minimum=0.0, exclusive=True)
    if cooldown is None:
        print(
            "health_monitor: cooldown (--cooldown / MONITOR_COOLDOWN_SECONDS) must be a finite number >= 0",
            file=sys.stderr,
        )
        return 2
    if timeout is None:
        print(
            "health_monitor: timeout (--timeout / MONITOR_TIMEOUT_SECONDS) must be a finite number > 0",
            file=sys.stderr,
        )
        return 2
    args.cooldown = cooldown
    args.timeout = timeout

    report = run_checks(
        fetch, args.gateway_url, args.web_url, args.timeout, args.expect_network
    )
    now = clock()
    state = load_state(args.state_file)
    action, new_state = decide_alert(report, state, now, args.cooldown)
    if action == "recovered" and args.no_recovery_alert:
        action = None

    webhook = env.get("ALERT_WEBHOOK_URL", "").strip()
    sent = "none"
    if action is not None and webhook:
        try:
            status = post(
                webhook,
                alert_payload(report, args.gateway_url, action == "recovered", now),
                args.timeout,
            )
            sent = f"HTTP {status}"
            if status >= 300 and action == "alert":
                new_state = dict(state)  # delivery failed: retry on the next run
        except (OSError, ValueError) as exc:
            sent = f"failed ({type(exc).__name__})"
            if action == "alert":
                new_state = dict(state)
    elif action is not None:
        sent = "no ALERT_WEBHOOK_URL"

    # Failover alerts bypass the cooldown: every failover is reported once, as soon as a run sees it.
    failover = detect_failover(state.get("rpc"), report.rpc)
    failover_sent = None
    rpc_state = report.rpc if report.rpc is not None else state.get("rpc")
    if failover is not None:
        failover_sent = "no ALERT_WEBHOOK_URL"
        if webhook:
            try:
                status = post(webhook, failover_payload(failover, args.gateway_url, now), args.timeout)
                failover_sent = f"HTTP {status}"
                if status >= 300:
                    rpc_state = state.get("rpc")  # delivery failed: alert again on the next run
            except (OSError, ValueError) as exc:
                failover_sent = f"failed ({type(exc).__name__})"
                rpc_state = state.get("rpc")
    if rpc_state is not None:
        new_state = {**new_state, "rpc": rpc_state}
    else:
        new_state = {key: value for key, value in new_state.items() if key != "rpc"}
    try:
        save_state(args.state_file, new_state)
    except OSError as exc:
        print(
            f"health_monitor: cannot write state file ({type(exc).__name__})",
            file=sys.stderr,
        )

    summary = {
        "ok": report.ok,
        "action": action,
        "alert": sent if action is not None else None,
        "checks": {c.name: c.ok for c in report.checks},
        "failures": [{"check": c.name, "detail": c.detail} for c in report.failures],
        "rpc_failover": failover,
        "rpc_failover_alert": failover_sent,
    }
    print(json.dumps(summary, sort_keys=True))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
