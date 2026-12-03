"""The JS ChannelBuyer parity vector (`channel_open.vector.json`) is exactly what the Python ChannelBuyer produces.

The JS test (packages/js-client/tests/channel-open.test.ts) builds the same open transactions with kaspa-wasm and
compares them to this file, so a Python drift fails here and a JS drift fails there."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("kaspa")
pytest.importorskip("kasgate_client")

HERE = Path(__file__).parent
VECTOR = HERE / "channel_open.vector.json"


def test_vector_is_current() -> None:
    result = subprocess.run(
        [sys.executable, str(HERE / "gen_channel_open_vector.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_vector_is_self_consistent() -> None:
    vector = json.loads(VECTOR.read_text())
    assert len(vector["cases"]) >= 3
    for case in vector["cases"]:
        expected = case["expected"]
        tx = expected["tx_without_signatures"]
        assert tx["outputs"][0]["value"] == case["capacity_sompi"]
        assert tx["outputs"][0]["covenant"]["covenantId"] == expected["covenant_id"]
        assert tx["outputs"][0]["covenant"]["authorizingInput"] == 0
        assert tx["outputs"][1]["covenant"] is None
        total = sum(int(item["utxo"]["amount"]) for item in tx["inputs"])
        assert (
            total
            == case["capacity_sompi"] + expected["fee_sompi"] + expected["change_sompi"]
        )
        assert expected["fee_sompi"] <= case["max_network_fee_sompi"]
        assert expected["register_body"] == {
            "slug": vector["slug"],
            "funding_txid": expected["txid"],
            "output_index": 0,
            "buyer_pubkey": expected["buyer_pubkey"],
            "capacity_sompi": case["capacity_sompi"],
        }
        assert all(
            s == {"length": 66, "prefix": "41", "suffix": "01"}
            for s in expected["signature_shape"]["inputs"]
        )
