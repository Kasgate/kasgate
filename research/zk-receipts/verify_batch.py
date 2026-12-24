#!/usr/bin/env python3
"""Batch + receipt signature verifier for the kasgate ZK receipts trial.

Research only. Testnet 10 research trial with a trial only single party trusted setup.
Nothing here touches the gateway, the SDKs or any payment path, and nothing touches a network.

Usage (from research/zk-receipts):
    python verify_batch.py --manifest manifests/batch_n3.json
    python verify_batch.py --all

A manifest (schema kasgate-zk-receipt-batch-manifest-v1) holds:
    n               strict integer batch size, 1 <= n <= 8
    batch_root      64 lowercase hex chars, the 32 byte SHA-256 batch root R
    proof_gnark_hex the Groth16 proof in gnark serialization (hex)
    slots           optional list of exactly 8 hex digests; slots[i] for i >= n must be 32 zero bytes
    receipts        exactly n entries, each:
                      receipt            the signed KasGate receipt object
                      response_body_hex  the raw response body the receipt attests to (hex)
                      gateway_pubkey     pinned 32 byte x only gateway receipt key (hex)
                      channel            required for channel receipts: channel_id, sequence,
                                         settled_sompi, request_method, request_target, request_body_hex

Checks, in order, failing closed (exit code 1) on the first failure:
    1. manifest structure, strict integer n in 1..8, receipt count == n, unused slots zero
    2. every receipt passes the existing buyer SDK verifier (verify_receipt, BIP-340)
    3. the batch root recomputed from the verified receipt digests equals batch_root
    4. the Groth16 proof verifies against the committed trial verifying key and [root_fe, n]

The Groth16 check runs the gnark verifier in circuit/cmd/zkrbatch. Set ZKR_BATCH_BIN to a prebuilt
binary, otherwise it is built once with "go build" into a temporary directory.
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "packages" / "buyer-sdk"))

from kasgate_client.receipt import verify_receipt  # noqa: E402

import zk_receipts as zk  # noqa: E402

SCHEMA = "kasgate-zk-receipt-batch-manifest-v1"
HEX32 = re.compile(r"^[0-9a-f]{64}$")
HEX = re.compile(r"^(?:[0-9a-f]{2})*$")
ZERO32 = "00" * 32
REQUIRED = ("schema", "n", "batch_root", "proof_gnark_hex", "receipts")
OPTIONAL = ("note", "slots")
ENTRY_REQUIRED = ("receipt", "response_body_hex", "gateway_pubkey")
ENTRY_OPTIONAL = ("channel",)
CHANNEL_FIELDS = ("channel_id", "sequence", "settled_sompi", "request_method", "request_target", "request_body_hex")
MANIFESTS_DIR = HERE / "manifests"


class BatchInvalid(Exception):
    """Any reason a batch manifest is rejected."""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise BatchInvalid(f"duplicate key {k!r} in manifest JSON")
        out[k] = v
    return out


def load_manifest(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BatchInvalid(f"cannot read manifest: {exc.strerror}") from None
    try:
        return json.loads(text, object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError as exc:
        raise BatchInvalid(f"manifest is not valid JSON: {exc.msg}") from None


def _hex_bytes(value: Any, what: str) -> bytes:
    if not isinstance(value, str) or not HEX.match(value):
        raise BatchInvalid(f"{what} must be lowercase hex")
    return bytes.fromhex(value)


def _int(value: Any, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BatchInvalid(f"{what} must be an integer")
    return value


def check_structure(m: Any) -> tuple[int, list[dict[str, Any]]]:
    if not isinstance(m, dict):
        raise BatchInvalid("manifest must be a JSON object")
    for k in REQUIRED:
        if k not in m:
            raise BatchInvalid(f"missing field {k}")
    unknown = sorted(set(m) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise BatchInvalid(f"unknown field {unknown[0]}")
    if m["schema"] != SCHEMA:
        raise BatchInvalid(f"schema must be {SCHEMA}")
    n = _int(m["n"], "n")
    if not 1 <= n <= zk.MAX_N:
        raise BatchInvalid(f"batch size n={n} is outside 1..8")
    if not isinstance(m["batch_root"], str) or not HEX32.match(m["batch_root"]):
        raise BatchInvalid("batch_root must be 64 lowercase hex chars")
    if not isinstance(m["proof_gnark_hex"], str) or not m["proof_gnark_hex"] or not HEX.match(m["proof_gnark_hex"]):
        raise BatchInvalid("proof_gnark_hex must be nonempty lowercase hex")
    receipts = m["receipts"]
    if not isinstance(receipts, list):
        raise BatchInvalid("receipts must be a list")
    if len(receipts) != n:
        raise BatchInvalid(f"wrong batch size: n={n} but {len(receipts)} receipts")
    for i, e in enumerate(receipts):
        if not isinstance(e, dict):
            raise BatchInvalid(f"receipt entry {i} must be an object")
        for k in ENTRY_REQUIRED:
            if k not in e:
                raise BatchInvalid(f"receipt entry {i} missing field {k}")
        extra = sorted(set(e) - set(ENTRY_REQUIRED) - set(ENTRY_OPTIONAL))
        if extra:
            raise BatchInvalid(f"receipt entry {i} has unknown field {extra[0]}")
        if not isinstance(e["receipt"], dict):
            raise BatchInvalid(f"receipt entry {i}: receipt must be an object")
    if "slots" in m:
        slots = m["slots"]
        if not isinstance(slots, list) or len(slots) != zk.MAX_N:
            raise BatchInvalid("slots must be a list of exactly 8 digests")
        for i, s in enumerate(slots):
            if not isinstance(s, str) or not HEX32.match(s):
                raise BatchInvalid(f"slot {i} must be 64 lowercase hex chars")
        for i in range(n, zk.MAX_N):
            if slots[i] != ZERO32:
                raise BatchInvalid(f"unused slot {i} (slot >= n={n}) holds nonzero data")
    return n, receipts


def verify_signatures(receipts: list[dict[str, Any]]) -> list[bytes]:
    """Every receipt must pass the existing buyer SDK verifier before its digest is used."""
    digests = []
    for i, e in enumerate(receipts):
        body = _hex_bytes(e["response_body_hex"], f"receipt entry {i}: response_body_hex")
        pk = e["gateway_pubkey"]
        if not isinstance(pk, str) or not HEX32.match(pk):
            raise BatchInvalid(f"receipt entry {i}: gateway_pubkey must be 64 lowercase hex chars")
        kwargs: dict[str, Any] = {}
        if "channel" in e:
            c = e["channel"]
            if not isinstance(c, dict) or sorted(c) != sorted(CHANNEL_FIELDS):
                raise BatchInvalid(f"receipt entry {i}: channel must hold exactly {', '.join(CHANNEL_FIELDS)}")
            kwargs = dict(
                channel_id=c["channel_id"],
                sequence=_int(c["sequence"], f"receipt entry {i}: sequence"),
                settled_sompi=_int(c["settled_sompi"], f"receipt entry {i}: settled_sompi"),
                request_method=c["request_method"],
                request_target=c["request_target"],
                request_body=_hex_bytes(c["request_body_hex"], f"receipt entry {i}: request_body_hex"),
            )
        try:
            verify_receipt(e["receipt"], body, pk, **kwargs)
            digests.append(zk.receipt_digest(e["receipt"]))
        except BatchInvalid:
            raise
        except Exception as exc:  # ReceiptInvalid, validation errors, bad types
            raise BatchInvalid(f"receipt {i} failed the receipt verifier: {type(exc).__name__}") from None
    return digests


_BIN: str | None = None


def _verifier_bin() -> str:
    global _BIN
    if _BIN:
        return _BIN
    env = os.environ.get("ZKR_BATCH_BIN")
    if env:
        if not (os.path.isfile(env) and os.access(env, os.X_OK)):
            raise BatchInvalid("ZKR_BATCH_BIN is not an executable file")
        _BIN = env
        return env
    go = shutil.which("go")
    if not go:
        raise BatchInvalid("Go toolchain not found and ZKR_BATCH_BIN not set")
    tmp = tempfile.mkdtemp(prefix="zkrbatch-")
    atexit.register(shutil.rmtree, tmp, True)
    out = os.path.join(tmp, "zkrbatch")
    p = subprocess.run(  # noqa: S603  (fixed argv, no shell)
        [go, "build", "-o", out, "./cmd/zkrbatch"],
        cwd=HERE / "circuit",
        capture_output=True,
        text=True,
        timeout=600,
    )
    if p.returncode != 0:
        raise BatchInvalid("could not build the Groth16 verifier (go build failed)")
    _BIN = out
    return out


def verify_groth16(proof_hex: str, root_fe: int, n: int) -> None:
    req = json.dumps({"proof_gnark_hex": proof_hex, "root_fe": str(root_fe), "n": n}) + "\n"
    try:
        p = subprocess.run(  # noqa: S603  (fixed argv, no shell)
            [_verifier_bin(), "verify", "-vk", str(HERE / "artifacts" / "vk.gnark.bin")],
            input=req,
            capture_output=True,
            text=True,
            timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise BatchInvalid("Groth16 verifier could not be run") from None
    lines = [ln for ln in p.stdout.splitlines() if ln.strip().startswith("{")]
    if p.returncode != 0 or len(lines) != 1:
        raise BatchInvalid("Groth16 verifier failed to produce a result")
    try:
        res = json.loads(lines[0])
    except json.JSONDecodeError:
        raise BatchInvalid("Groth16 verifier returned an unreadable result") from None
    if res.get("ok") is not True:
        raise BatchInvalid(f"Groth16 proof rejected: {res.get('error', 'verification failed')}")


def check_vk_pin() -> None:
    try:
        vk = bytes.fromhex((HERE / "artifacts" / "vk.ark.hex").read_text().strip())
        setup = json.loads((HERE / "artifacts" / "setup.json").read_text())
    except (OSError, ValueError):
        raise BatchInvalid("committed verifying key or setup.json unreadable") from None
    if hashlib.sha256(vk).hexdigest() != setup.get("vk_ark_sha256"):
        raise BatchInvalid("committed verifying key does not match setup.json")


def verify_manifest(m: Any) -> dict[str, Any]:
    n, receipts = check_structure(m)
    digests = verify_signatures(receipts)
    if "slots" in m:
        for i in range(n):
            if m["slots"][i] != digests[i].hex():
                raise BatchInvalid(f"slot {i} does not match the digest of receipt {i}")
    root = zk.batch_root(digests)
    if root.hex() != m["batch_root"]:
        raise BatchInvalid("recomputed Merkle batch root does not equal manifest batch_root")
    check_vk_pin()
    verify_groth16(m["proof_gnark_hex"], zk.root_field(root), n)
    return {"n": n, "batch_root": root.hex()}


def verify_file(path: Path) -> dict[str, Any]:
    return verify_manifest(load_manifest(path))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify a ZK receipt batch manifest with receipt signatures.")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--manifest", type=Path, help="batch manifest JSON")
    g.add_argument("--all", action="store_true", help="verify every manifests/batch_n*.json")
    args = ap.parse_args(argv)
    paths = sorted(MANIFESTS_DIR.glob("batch_n*.json")) if args.all else [args.manifest]
    if not paths:
        print("FAIL no manifests found", file=sys.stderr)
        return 1
    failed = False
    for p in paths:
        try:
            r = verify_file(p)
            print(f"OK {p.name} n={r['n']} batch_root={r['batch_root']}")
        except BatchInvalid as exc:
            failed = True
            print(f"FAIL {p.name}: {exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
