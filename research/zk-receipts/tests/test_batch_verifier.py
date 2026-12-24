"""Batch + receipt signature verifier tests (docs/ZK_RECEIPTS_ROADMAP_SPEC.md section 6).

Positive: committed manifests for every batch size 1 <= N <= 8 verify real BIP-340 receipt signatures,
recompute the Merkle root and verify the Groth16 proof.
Negative: one byte receipt or signature tamper, tampered root, wrong batch size, sizes outside 1..8,
proof moved to another batch, altered proof bytes, nonzero unused slots, malformed or missing fields.
Isolation: the verifier only reads research files and the buyer SDK receipt module.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent.parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))

import verify_batch as vb  # noqa: E402

SIZES = list(range(1, 9))


def manifest(n: int) -> dict[str, Any]:
    return json.loads((vb.MANIFESTS_DIR / f"batch_n{n}.json").read_text())


def write(tmp_path: Path, m: Any, name: str = "m.json") -> Path:
    p = tmp_path / name
    p.write_text(m if isinstance(m, str) else json.dumps(m))
    return p


def rejected(m: Any) -> str:
    with pytest.raises(vb.BatchInvalid) as ei:
        vb.verify_manifest(m)
    return str(ei.value)


def flip_hex_byte(h: str, pos: int) -> str:
    b = bytearray.fromhex(h)
    b[pos] ^= 0x01
    return b.hex()


# ---------------------------------------------------------------- positive


@pytest.mark.parametrize("n", SIZES)
def test_positive_batch_verifies_signatures_root_and_proof(n: int) -> None:
    m = manifest(n)
    r = vb.verify_manifest(m)
    assert r["n"] == n and r["batch_root"] == m["batch_root"]
    digests = vb.verify_signatures(m["receipts"])
    assert len(digests) == n
    assert vb.zk.batch_root(digests).hex() == m["batch_root"]


@pytest.mark.parametrize("n", SIZES)
def test_positive_batch_proof_file_matches_manifest(n: int) -> None:
    m = manifest(n)
    pf = json.loads((HERE / "artifacts" / "proofs" / "batches" / f"batch_n{n}.json").read_text())
    assert pf["n"] == n and pf["batch_root"] == m["batch_root"]
    assert pf["proof_gnark_hex"] == m["proof_gnark_hex"]
    assert len(bytes.fromhex(pf["proof_ark_hex"])) == 128


def test_positive_batches_cover_every_size_and_both_receipt_kinds() -> None:
    assert sorted(int(p.stem[7:]) for p in vb.MANIFESTS_DIR.glob("batch_n*.json")) == SIZES
    kinds = {("payment_kind" in e["receipt"]) for n in SIZES for e in manifest(n)["receipts"]}
    assert kinds == {True, False}


def test_cli_all_passes_and_single_manifest_passes() -> None:
    assert vb.main(["--all"]) == 0
    assert vb.main(["--manifest", str(vb.MANIFESTS_DIR / "batch_n8.json")]) == 0


def test_cli_subprocess_exit_codes(tmp_path: Path) -> None:
    ok = subprocess.run(  # noqa: S603
        [sys.executable, str(HERE / "verify_batch.py"), "--all"], capture_output=True, text=True, timeout=600
    )
    assert ok.returncode == 0 and ok.stdout.count("OK batch_n") == 8
    m = manifest(4)
    m["batch_root"] = flip_hex_byte(m["batch_root"], 0)
    bad = subprocess.run(  # noqa: S603
        [sys.executable, str(HERE / "verify_batch.py"), "--manifest", str(write(tmp_path, m))],
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert bad.returncode == 1 and "FAIL" in bad.stdout


# ---------------------------------------------------------------- receipt tamper


@pytest.mark.parametrize("n", SIZES)
def test_one_byte_signature_tamper_fails(n: int) -> None:
    m = manifest(n)
    for i in range(n):
        t = copy.deepcopy(m)
        t["receipts"][i]["receipt"]["gateway_signature"] = flip_hex_byte(
            t["receipts"][i]["receipt"]["gateway_signature"], 10
        )
        assert "receipt verifier" in rejected(t)


@pytest.mark.parametrize(
    "field,value",
    [("response_status", 201), ("endpoint_slug", "kas-pricf"), ("settled_at", "2026-12-03T09:15:01.000Z")],
)
def test_one_field_receipt_tamper_fails(field: str, value: Any) -> None:
    m = manifest(5)
    m["receipts"][2]["receipt"][field] = value
    assert "receipt verifier" in rejected(m)


def test_one_byte_response_body_tamper_fails() -> None:
    m = manifest(3)
    m["receipts"][0]["response_body_hex"] = flip_hex_byte(m["receipts"][0]["response_body_hex"], 1)
    assert "receipt verifier" in rejected(m)


def test_channel_receipt_with_wrong_sequence_fails() -> None:
    m = manifest(2)
    m["receipts"][1]["channel"]["sequence"] += 1
    assert "receipt verifier" in rejected(m)


def test_channel_receipt_without_channel_context_fails() -> None:
    m = manifest(2)
    del m["receipts"][1]["channel"]
    assert "receipt verifier" in rejected(m)


def test_wrong_pinned_gateway_pubkey_fails() -> None:
    m = manifest(1)
    m["receipts"][0]["gateway_pubkey"] = flip_hex_byte(m["receipts"][0]["gateway_pubkey"], 0)
    assert "receipt verifier" in rejected(m)


def test_receipt_order_swap_fails_root_check() -> None:
    m = manifest(3)
    m["receipts"][0], m["receipts"][1] = m["receipts"][1], m["receipts"][0]
    m.pop("slots")
    assert "Merkle batch root" in rejected(m)


# ---------------------------------------------------------------- root, size, proof


@pytest.mark.parametrize("n", SIZES)
def test_tampered_merkle_root_fails(n: int) -> None:
    m = manifest(n)
    m["batch_root"] = flip_hex_byte(m["batch_root"], 31)
    assert "Merkle batch root" in rejected(m)


@pytest.mark.parametrize("n", [2, 3, 5, 8])
def test_wrong_batch_size_fails(n: int) -> None:
    m = manifest(n)
    m["n"] = n - 1
    assert "wrong batch size" in rejected(m)
    m = manifest(n)
    m["n"] = n + 1 if n < 8 else n
    if n < 8:
        assert "wrong batch size" in rejected(m)


@pytest.mark.parametrize("bad", [0, -1, 9, 100, True, False, 2.0, "2", None, [2]])
def test_batch_size_outside_range_or_not_strict_int_fails(bad: Any) -> None:
    m = manifest(2)
    m["n"] = bad
    msg = rejected(m)
    assert "outside 1..8" in msg or "must be an integer" in msg


@pytest.mark.parametrize("src,dst", [(1, 2), (2, 1), (3, 4), (8, 7), (7, 8), (2, 8)])
def test_proof_moved_to_another_batch_fails(src: int, dst: int) -> None:
    m = manifest(dst)
    m["proof_gnark_hex"] = manifest(src)["proof_gnark_hex"]
    assert "Groth16 proof rejected" in rejected(m)


@pytest.mark.parametrize("pos", [0, 5, 40, 64, 100, 127])
def test_altered_proof_bytes_fail(pos: int) -> None:
    m = manifest(6)
    raw = bytearray.fromhex(m["proof_gnark_hex"])
    raw[pos] ^= 0x01
    m["proof_gnark_hex"] = raw.hex()
    assert "Groth16 proof rejected" in rejected(m)


def test_truncated_proof_fails() -> None:
    m = manifest(6)
    m["proof_gnark_hex"] = m["proof_gnark_hex"][:-20]
    assert "Groth16 proof rejected" in rejected(m)


def test_committed_trial_proof_of_other_batch_fails() -> None:
    m = manifest(8)
    m["proof_gnark_hex"] = json.loads((HERE / "artifacts" / "proofs" / "n8_mixed.json").read_text())["proof_gnark_hex"]
    assert "Groth16 proof rejected" in rejected(m)


# ---------------------------------------------------------------- unused slots


@pytest.mark.parametrize("n", [1, 3, 7])
def test_nonzero_data_in_unused_slot_fails(n: int) -> None:
    for slot in range(n, 8):
        m = manifest(n)
        m["slots"][slot] = "00" * 31 + "01"
        assert f"unused slot {slot}" in rejected(m)


def test_used_slot_not_matching_receipt_digest_fails() -> None:
    m = manifest(4)
    m["slots"][2] = flip_hex_byte(m["slots"][2], 0)
    assert "does not match the digest" in rejected(m)


@pytest.mark.parametrize("slots", [[], ["00" * 32] * 7, ["00" * 32] * 9, "00", [0] * 8])
def test_malformed_slots_fail(slots: Any) -> None:
    m = manifest(3)
    m["slots"] = slots
    rejected(m)


# ---------------------------------------------------------------- malformed manifests


@pytest.mark.parametrize("field", ["schema", "n", "batch_root", "proof_gnark_hex", "receipts"])
def test_missing_required_field_fails(field: str) -> None:
    m = manifest(2)
    del m[field]
    assert "missing field" in rejected(m)


@pytest.mark.parametrize("field", ["receipt", "response_body_hex", "gateway_pubkey"])
def test_missing_receipt_entry_field_fails(field: str) -> None:
    m = manifest(2)
    del m["receipts"][1][field]
    assert "missing field" in rejected(m)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.update(schema="other"),
        lambda m: m.update(extra=1),
        lambda m: m.update(batch_root=m["batch_root"].upper()),
        lambda m: m.update(batch_root=m["batch_root"][:-2]),
        lambda m: m.update(proof_gnark_hex="zz"),
        lambda m: m.update(proof_gnark_hex=""),
        lambda m: m.update(receipts={}),
        lambda m: m["receipts"].__setitem__(0, "x"),
        lambda m: m["receipts"][0].update(extra=1),
        lambda m: m["receipts"][0].update(response_body_hex="abc"),
        lambda m: m["receipts"][1].update(channel={"channel_id": "00"}),
    ],
)
def test_malformed_manifest_fields_fail(mutate: Any) -> None:
    m = manifest(2)
    mutate(m)
    rejected(m)


@pytest.mark.parametrize("text", ["[]", "null", "42", "{", '{"schema": "x", "schema": "y"}'])
def test_non_object_invalid_or_duplicate_key_json_fails(tmp_path: Path, text: str) -> None:
    with pytest.raises(vb.BatchInvalid):
        vb.verify_file(write(tmp_path, text))


def test_missing_manifest_file_fails(tmp_path: Path) -> None:
    with pytest.raises(vb.BatchInvalid):
        vb.verify_file(tmp_path / "nope.json")
    assert vb.main(["--manifest", str(tmp_path / "nope.json")]) == 1


def test_missing_groth16_verifier_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZKR_BATCH_BIN", "/nonexistent/zkrbatch")
    monkeypatch.setattr(vb, "_BIN", None)
    assert "ZKR_BATCH_BIN" in rejected(manifest(1))
    monkeypatch.setattr(vb, "_BIN", None)


# ---------------------------------------------------------------- isolation


def test_isolation_no_gateway_or_payment_path_imports() -> None:
    code = (
        f"import sys; sys.path.insert(0, {str(HERE)!r}); import verify_batch; "
        "bad=[m for m in sys.modules if m == 'app' or m.startswith('app.') or m.startswith('kasgate_gateway')]; "
        "print(','.join(sorted(bad)))"
    )
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)  # noqa: S603
    assert p.returncode == 0, p.stderr
    assert p.stdout.strip() == ""
    src = (HERE / "verify_batch.py").read_text()
    for needle in ("apps/gateway", "apps.gateway", "requests.", "httpx.Client", "socket"):
        assert needle not in src


def test_isolation_manifests_hold_no_private_key_material() -> None:
    for p in vb.MANIFESTS_DIR.glob("*.json"):
        text = p.read_text().lower()
        for needle in ("secret", "private", "keypair", "seed"):
            assert needle not in text, (p.name, needle)
