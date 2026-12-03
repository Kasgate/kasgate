"""Cross-check the shared JS channel.sil template fixture against the gateway compiler.

The fixture lives at tests/fixtures/channel-script/gateway_vectors.json and is also used by
packages/js-client. This test does not change channel open, close, treasury, fee or mainnet logic.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from app.channels.covenant import (
    SOURCE_PATH,
    SOURCE_SHA256,
    p2sh_address,
    p2sh_script_public_key,
    redeem_script,
)

PINNED_SOURCE_SHA256 = "76c21489e2570db2bc0ade5c46e0f6d2e6d62ce0bc3789246b26a612c71a904a"
FIXTURE = Path(__file__).resolve().parents[3] / "tests" / "fixtures" / "channel-script" / "gateway_vectors.json"


def test_channel_sil_sha256_matches_the_pinned_hash() -> None:
    digest = hashlib.sha256(SOURCE_PATH.read_bytes()).hexdigest()
    assert digest == SOURCE_SHA256 == PINNED_SOURCE_SHA256


def test_shared_fixture_matches_gateway_redeem_and_p2sh() -> None:
    vectors = json.loads(FIXTURE.read_text())
    assert isinstance(vectors, list)
    assert len(vectors) == 300
    addresses = set()
    for row in vectors:
        assert row["network"] == 0x02
        assert row["max_miner_fee"] == 2_000_000
        assert str(row["treasury_address"]).startswith("kaspatest:")
        assert str(row["p2sh_address"]).startswith("kaspatest:")
        buyer = bytes.fromhex(row["buyer"])
        merchant = bytes.fromhex(row["merchant"])
        redeem = redeem_script(buyer, merchant, row["treasury_address"], int(row["timeout_daa"]))
        assert redeem.hex() == row["redeem"]
        assert p2sh_script_public_key(redeem).hex() == row["p2sh_spk"]
        assert p2sh_address(redeem) == row["p2sh_address"]
        addresses.add(row["p2sh_address"])
    assert len(addresses) == 300
