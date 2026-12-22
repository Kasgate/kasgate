"""Print the X-KasGate-Signature header the KasGate Gateway would send.

Usage: secret, timestamp and base64 body (plus optional previous secret) are read from KG_* env vars.
Loads the gateway's own signer functions (compute_signature / signature_header in app/webhooks.py) from source.
"""

import ast
import base64
import hashlib
import hmac
import os
import sys
from collections.abc import Sequence

here = os.path.dirname(os.path.abspath(__file__))
source_path = os.path.join(here, "..", "..", "..", "apps", "gateway", "app", "webhooks.py")
tree = ast.parse(open(source_path, encoding="utf-8").read())
wanted = {"compute_signature", "signature_header"}
funcs = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
if len(funcs) != len(wanted):
    raise RuntimeError("signer functions not found")
namespace = {"hashlib": hashlib, "hmac": hmac, "Sequence": Sequence}
exec(compile(ast.Module(body=funcs, type_ignores=[]), source_path, "exec"), namespace)  # noqa: S102

prev = os.environ.get("KG_PREV", "")
print(namespace["signature_header"](
    os.environ["KG_SECRET"],
    int(os.environ["KG_T"]),
    base64.b64decode(os.environ["KG_BODY_B64"]),
    also=(prev,) if prev else (),
))
