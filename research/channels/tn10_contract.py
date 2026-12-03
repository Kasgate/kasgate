"""Test-key derivation and dual compilation (silverc v1.0.2 vs SDK compiler). Testnet-10 only; no key printed."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps" / "gateway"))

import kaspa.experimental.silverscript as silverscript  # noqa: E402
from kaspa import PrivateKey  # noqa: E402

from app.bip340 import public_key_from_secret  # noqa: E402
from tn10_common import wallet_key_path  # noqa: E402


def silverc_path() -> Path:
    raw = os.environ.get("KASGATE_SILVERC", "").strip()
    if not raw:
        raise SystemExit("set KASGATE_SILVERC to the silverc binary")
    return Path(raw)


CONTRACT: Final = Path(__file__).with_name("channel.sil")
_N: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
NETWORK_BYTE: Final = 2  # testnet-10


def derive_secret(label: str) -> bytes:
    """Throwaway test key derived from the wallet key (reproducible, never stored or printed)."""
    wallet = bytes.fromhex(wallet_key_path().read_text().strip())
    digest = hashlib.sha256(b"kasgate-channel-test|" + label.encode() + b"|" + wallet).digest()
    return ((int.from_bytes(digest, "big") % (_N - 1)) + 1).to_bytes(32, "big")


@dataclass(frozen=True)
class Keys:
    buyer: bytes
    seller: bytes
    treasury: bytes

    def pub(self, role: str) -> bytes:
        return public_key_from_secret(getattr(self, role))

    def kaspa_key(self, role: str) -> PrivateKey:
        return PrivateKey(getattr(self, role).hex())


def make_keys(tag: str) -> Keys:
    return Keys(derive_secret(f"{tag}|buyer"), derive_secret(f"{tag}|seller"), derive_secret(f"{tag}|treasury"))


def p2pk_spk(pubkey: bytes) -> bytes:
    return b"\x00\x00\x20" + pubkey + b"\xac"


def ctor_values(keys: Keys, timeout_age_daa: int, max_miner_fee: int) -> list[Any]:
    return [
        keys.pub("buyer"),
        keys.pub("seller"),
        p2pk_spk(keys.pub("treasury")),
        bytes([NETWORK_BYTE]),
        timeout_age_daa,
        max_miner_fee,
    ]


def _ctor_json(values: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for value in values:
        if isinstance(value, bytes):
            out.append({"kind": "bytes", "value": list(value)})
        else:
            out.append({"kind": "int", "value": value})
    return out


@dataclass(frozen=True)
class Compiled:
    artifact: silverscript.ContractArtifact
    redeem_v102: bytes
    redeem_sdk: bytes

    @property
    def identical(self) -> bool:
        return self.redeem_v102 == self.redeem_sdk


def compile_both(values: list[Any]) -> Compiled:
    with tempfile.TemporaryDirectory() as tmp:
        args_path = Path(tmp) / "args.json"
        out_path = Path(tmp) / "artifact.json"
        args_path.write_text(json.dumps(_ctor_json(values)))
        subprocess.run(
            [str(silverc_path()), str(CONTRACT), "--constructor-args", str(args_path), "-o", str(out_path)],
            check=True,
            capture_output=True,
        )
        artifact = silverscript.load_artifact(out_path.read_text())
    sdk = silverscript.compile(CONTRACT.read_text(), values)
    return Compiled(artifact, bytes(artifact.bytecode), bytes(sdk.bytecode))
