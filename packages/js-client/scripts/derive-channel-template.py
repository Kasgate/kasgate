#!/usr/bin/env python3
"""Derive channel-template.json from a channel.sil with kaspa 2.1.0's bundled SilverScript compiler.

Usage (kaspa==2.1.0 installed):  python3 derive-channel-template.py [path/to/channel.sil] [out.json]

Compiles the source with sentinel constructor arguments whose canonical push encodings are unique byte strings, splits
the bytecode into constant segments and argument slots, and then proves the template against the compiler on a
corpus of argument variants (every script-num size class, several treasury lengths, random keys and all 256 network
bytes). The kaspa 2.1.0 bundled compiler is byte-identical to silverc (silverscript-lang 1.0.2 @7eb0463).
"""

from __future__ import annotations

import hashlib
import json
import random
import sys
from pathlib import Path

import kaspa.experimental.silverscript as ss

HERE = Path(__file__).resolve().parent
DEFAULT_SRC = HERE.parent.parent.parent / "apps" / "gateway" / "app" / "channels" / "channel.sil"
DEFAULT_OUT = HERE / "channel-template.json"
ARGS = ["buyer", "seller", "treasury_spk", "network", "timeout_daa", "max_miner_fee"]


def push_data(data: bytes) -> bytes:
    n = len(data)
    if n == 0:
        return b"\x00"
    if n <= 75:
        return bytes([n]) + data
    if n <= 0xFF:
        return bytes([0x4C, n]) + data
    if n <= 0xFFFF:
        return bytes([0x4D]) + n.to_bytes(2, "little") + data
    return bytes([0x4E]) + n.to_bytes(4, "little") + data


def push_int(v: int) -> bytes:
    if v == 0:
        return b"\x00"
    if v == -1:
        return b"\x4f"
    if 1 <= v <= 16:
        return bytes([0x50 + v])
    neg, mag, out = v < 0, abs(v), bytearray()
    while mag:
        out.append(mag & 0xFF)
        mag >>= 8
    if out[-1] & 0x80:
        out.append(0x80 if neg else 0x00)
    elif neg:
        out[-1] |= 0x80
    return push_data(bytes(out))


def encode(args: dict) -> dict[str, bytes]:
    return {
        "buyer": push_data(args["buyer"]),
        "seller": push_data(args["seller"]),
        "treasury_spk": push_data(args["treasury_spk"]),
        "network": push_data(bytes([args["network"]])),
        "timeout_daa": push_int(args["timeout_daa"]),
        "max_miner_fee": push_int(args["max_miner_fee"]),
    }


def compile_args(source: str, a: dict) -> bytes:
    ctor = [a["buyer"], a["seller"], a["treasury_spk"], bytes([a["network"]]), a["timeout_daa"], a["max_miner_fee"]]
    return bytes(ss.compile(source, ctor).bytecode)


def derive(source: str) -> list[dict]:
    sentinel = {
        "buyer": bytes([0xB1] * 32),
        "seller": bytes([0xC2] * 32),
        "treasury_spk": b"\x00\x00\x20" + bytes([0xD3] * 32) + b"\xac",
        "network": 0xE7,
        "timeout_daa": 0x0ABCDEF1,
        "max_miner_fee": 0x0123456789AB,
    }
    code = compile_args(source, sentinel)
    enc = encode(sentinel)
    hits: list[tuple[int, str]] = []
    for name, e in enc.items():
        start = 0
        while (i := code.find(e, start)) != -1:
            hits.append((i, name))
            start = i + len(e)
    hits.sort()
    parts: list[dict] = []
    pos = 0
    for i, name in hits:
        if i < pos:
            raise SystemExit("overlapping sentinel hits; choose other sentinels")
        parts.append({"const": code[pos:i].hex()})
        parts.append({"arg": name})
        pos = i + len(enc[name])
    parts.append({"const": code[pos:].hex()})
    return parts


def render(parts: list[dict], a: dict) -> bytes:
    enc = encode(a)
    return b"".join(bytes.fromhex(p["const"]) if "const" in p else enc[p["arg"]] for p in parts)


def prove(source: str, parts: list[dict]) -> int:
    rng = random.Random(0x6B61736761)
    ints = [0, 1, 2, 16, 17, 127, 128, 255, 256, 32767, 32768, 65535, 65536, 2**23 - 1, 2**23, 2**31 - 1, 2**31, 2**32 - 1]
    fees = ints + [2**39, 2**47 - 1, 2**55, 2**63 - 1, -1, -2, -128, -129, -(2**31), -(2**63) + 1]
    n = 0
    for _ in range(400):
        spk_len = rng.choice([0, 1, 34, 35, 36, 37, 75, 76, 200, 255, 256, 300])
        a = {
            "buyer": rng.randbytes(32),
            "seller": rng.randbytes(32),
            "treasury_spk": rng.randbytes(spk_len),
            "network": rng.randrange(256),
            "timeout_daa": rng.choice(ints),
            "max_miner_fee": rng.choice(fees),
        }
        if compile_args(source, a) != render(parts, a):
            raise SystemExit(f"template mismatch for {a}")
        n += 1
    return n


def main() -> None:
    src_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SRC
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_OUT
    raw = src_path.read_bytes()
    source = raw.decode("utf-8")
    parts = derive(source)
    proved = prove(source, parts)
    slot_counts = {k: sum(1 for p in parts if p.get("arg") == k) for k in ARGS}
    const_total = sum(len(p["const"]) // 2 for p in parts if "const" in p)
    existing = json.loads(out_path.read_text()) if out_path.exists() else {}
    doc = {k: v for k, v in existing.items() if k not in ("source_sha256", "parts", "slot_counts", "const_total_bytes")}
    doc["source_sha256"] = hashlib.sha256(raw).hexdigest()
    doc["parts"] = parts
    doc["slot_counts"] = slot_counts
    doc["const_total_bytes"] = const_total
    ordered = {k: doc[k] for k in ["format", "source", "source_sha256", "compiler", "constructor", "encodings", "constraints", "parts", "slot_counts", "const_total_bytes"] if k in doc}
    out_path.write_text(json.dumps(ordered, indent=2) + "\n")
    print(f"wrote {out_path}: {len(parts)} parts, slots {slot_counts}, const bytes {const_total}, proved on {proved} variants")


if __name__ == "__main__":
    main()
