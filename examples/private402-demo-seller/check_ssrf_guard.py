"""Read-only check of the gateway SSRF guard (imports the repo's gateway code; changes nothing, makes no network
call: IP literals resolve locally).

Usage:
    python check_ssrf_guard.py
GATEWAY_DIR defaults to ../../apps/gateway relative to this file. It shows that the proposed origin upstream
http://<origin public IP>/_demo-seller passes the guard while loopback, private, link-local and localhost
upstreams stay rejected, so the demo needs no change to the SSRF guard.
"""

import asyncio
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, os.environ.get("GATEWAY_DIR", str(HERE.parents[1] / "apps" / "gateway")))
os.environ.setdefault("KASPA_NETWORK", "kaspa:testnet-10")
os.environ.setdefault(
    "KASGATE_TREASURY_ADDRESS", "kaspatest:qzxwgn9qu5mxn379rkp54zs729hrsr5v6045eu8hpze0x8r8caq57w49l62en"
)
os.environ.setdefault("ENCRYPTION_KEY", "A" * 43 + "=")  # placeholder, not a real key
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u@/unused?host=/nonexistent")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/15")
os.environ.setdefault("PUBLIC_BASE_URL", "http://gateway.test")

from app.proxy import build_upstream_url  # noqa: E402
from app.schemas import _reject_private_host  # noqa: E402
from app.security import UpstreamBlockedError, resolve_public_address  # noqa: E402
from pydantic import HttpUrl  # noqa: E402

URLS = [
    "http://51.79.172.254/_demo-seller",
    "http://51.79.172.254:8402/x",
    "https://kasgate.dagvault.io/x",
    "http://127.0.0.1:8402/x",
    "http://172.17.0.1/x",
    "http://10.0.0.5/x",
    "http://localhost/x",
    "http://[::1]/x",
    "http://169.254.169.254/x",
]


async def main() -> None:
    for url in URLS:
        try:
            _reject_private_host(HttpUrl(url))
            create = "accepted"
        except ValueError:
            create = "REJECTED"
        host = HttpUrl(url).host
        port = HttpUrl(url).port
        try:
            await resolve_public_address(host, port)
            connect = "allowed"
        except UpstreamBlockedError:
            connect = "BLOCKED"
        except Exception as exc:  # report unexpected failures instead of hiding them
            connect = type(exc).__name__
        print(f"{url:40} create-time:{create:9} connect-time:{connect}")
    print(build_upstream_url("http://51.79.172.254/_demo-seller", "echo", "a=1"))


asyncio.run(main())
