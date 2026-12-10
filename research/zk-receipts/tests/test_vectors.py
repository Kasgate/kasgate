"""Python side of the trial: digests from real fixture receipts, the reference tree, and agreement
with the committed proof files (whose public inputs the Go prover and the Kaspa engine consume)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import zk_receipts as zk  # noqa: E402


def test_vectors_json_is_reproducible() -> None:
    assert json.loads(zk.VECTORS_PATH.read_text()) == zk.build_vectors()


def test_fixture_digests_are_sha256_of_jcs_signed_bytes() -> None:
    for fx in zk.fixture_receipts():
        signed = zk.receipt_signed_bytes(fx["receipt"])
        assert b"gateway_signature" not in signed
        assert hashlib.sha256(signed).hexdigest() == fx["pinned_digest"]
        assert zk.receipt_digest(fx["receipt"]).hex() == fx["pinned_digest"]


def test_digest_ignores_signature_but_not_fields() -> None:
    fx = zk.fixture_receipts()[0]["receipt"]
    other_sig = dict(fx, gateway_signature="00" * 64)
    assert zk.receipt_digest(other_sig) == zk.receipt_digest(fx)
    changed = dict(fx, response_status=201)
    assert zk.receipt_digest(changed) != zk.receipt_digest(fx)


def test_tree_domain_separation_and_padding() -> None:
    d = [bytes(32)]
    assert zk.leaf_hash(d[0]) != zk.EMPTY_LEAF
    # same tree slots but different N give different roots (N is hashed into R)
    a = [zk.synthetic_digest(i) for i in range(3)]
    assert zk.batch_root(a) != zk.batch_root(a[:2])
    # an explicit digest equal to the EMPTY constant is still a leaf, not padding
    assert zk.tree_root([zk.EMPTY_LEAF]) != zk.tree_root([zk.EMPTY_LEAF, zk.EMPTY_LEAF])
    for bad in ([], [bytes(32)] * 9):
        with pytest.raises(ValueError):
            zk.batch_root(bad)
    assert zk.root_field(b"\xff" * 32) == (1 << 253) - 1 < zk.BN254_R


def test_merkle_path_recomputes_tree_root() -> None:
    ds = [zk.synthetic_digest(i) for i in range(5)]
    for idx in range(5):
        node = zk.leaf_hash(ds[idx])
        i = idx
        for sib in zk.merkle_path(ds, idx):
            s = bytes.fromhex(sib)
            node = zk.node_hash(node, s) if i % 2 == 0 else zk.node_hash(s, node)
            i //= 2
        assert node == zk.tree_root(ds)


def test_committed_proof_files_match_vectors() -> None:
    vec = json.loads(zk.VECTORS_PATH.read_text())["cases"]
    for name, case in vec.items():
        pf = json.loads((HERE / "artifacts" / "proofs" / f"{name}.json").read_text())
        assert pf["n"] == case["n"]
        assert pf["batch_root"] == case["batch_root"]
        assert pf["root_fe"] == case["root_fe"]
        assert pf["public_inputs_fr_le"] == case["public_inputs_fr_le"]
        assert len(bytes.fromhex(pf["proof_ark_hex"])) == 128
    vk = bytes.fromhex((HERE / "artifacts" / "vk.ark.hex").read_text().strip())
    setup = json.loads((HERE / "artifacts" / "setup.json").read_text())
    assert len(vk) == 328 and hashlib.sha256(vk).hexdigest() == setup["vk_ark_sha256"]
    assert int.from_bytes(vk[224:232], "little") == 3  # gamma_abc: 1 + 2 public inputs
