"""Cross-language request_sha256 fingerprints from CONTRACTS (offline, no gateway)."""

from __future__ import annotations

import json
from pathlib import Path

from kasgate_client.receipt import request_sha256

VECTOR = Path(__file__).with_name("request_sha256.vector.json")


def test_python_hasher_matches_the_shared_vector() -> None:
    payload = json.loads(VECTOR.read_text())
    cases = payload["hash_cases"]
    assert {entry["name"] for entry in cases} >= {"GET with query", "POST with body", "GET empty body"}
    for entry in cases:
        body = entry["body_utf8"].encode("utf-8")
        assert request_sha256(entry["method"], entry["target"], body) == entry["request_sha256"], entry["name"]
