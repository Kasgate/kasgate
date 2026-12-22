"""Print the X-KasGate-Signature header the KasGate Gateway would send.

Usage: python3 gateway_sign.py   (secret, timestamp, base64 body and optional previous secret in KG_* env vars)

Loads the gateway's own signer functions (compute_signature / signature_header in app/webhooks.py); otherwise uses the
identical formula documented in app/webhooks.py: "t=<unix>,v1=<hex HMAC-SHA256(secret, '<t>.<body>')>".
"""

import base64
import hashlib
import hmac
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "apps", "gateway"))

try:
    # Load only the gateway's signer functions from source, without importing app settings.
    import ast

    source_path = os.path.join(sys.path[0], "app", "webhooks.py")
    tree = ast.parse(open(source_path, encoding="utf-8").read())
    wanted = {"compute_signature", "signature_header"}
    funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    if len(funcs) != len(wanted):
        raise RuntimeError("signer functions not found")
    from collections.abc import Sequence
    from typing import Final  # noqa: F401

    namespace = {"hashlib": hashlib, "hmac": hmac, "Sequence": Sequence}
    module = ast.Module(body=funcs, type_ignores=[])
    exec(compile(module, source_path, "exec"), namespace)  # noqa: S102 - gateway source from this repo
    signature_header = namespace["signature_header"]
    SOURCE = "gateway"
except Exception:  # noqa: BLE001 - gateway source unavailable: use the documented formula.

    def signature_header(secret, timestamp, body, also=()):
        parts = [f"t={timestamp}"]
        for key in (secret, *also):
            signed = str(timestamp).encode("ascii") + b"." + body
            parts.append("v1=" + hmac.new(key.encode("utf-8"), signed, hashlib.sha256).hexdigest())
        return ",".join(parts)

    SOURCE = "formula"

prev = os.environ.get("KG_PREV", "")
header = signature_header(
    os.environ["KG_SECRET"],
    int(os.environ["KG_T"]),
    base64.b64decode(os.environ["KG_BODY_B64"]),
    also=(prev,) if prev else (),
)
print(SOURCE + " " + header)
