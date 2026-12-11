"""Local smoke over a real socket: starts uvicorn (factory mode, like compose.yml) with a throwaway key.

Binds 127.0.0.1 only. Usage:
    PYTHONDONTWRITEBYTECODE=1 python smoke_local.py
BUYER_SDK_DIR defaults to ../../packages/buyer-sdk relative to this file.
"""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SDK = os.environ.get("BUYER_SDK_DIR", str(HERE.parents[1] / "packages" / "buyer-sdk"))
sys.path.insert(0, SDK)

import httpx  # noqa: E402
from kasgate_client.private402 import InnerMessage, open_response, seal_request  # noqa: E402
from kasgate_client.private_seller import SellerKey  # noqa: E402


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        key_path = Path(tmp) / "k"
        key = SellerKey.generate_file(key_path)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        env = {
            **os.environ,
            "SELLER_KEY_PATH": str(key_path),
            "PYTHONPATH": f"{SDK}:{HERE}",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "seller_app:create_app",
                "--factory",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--no-access-log",
                "--no-server-header",
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(base_url=base) as http:
                health = None
                for _ in range(50):
                    try:
                        health = await http.get("/healthz")
                        break
                    except httpx.TransportError:
                        await asyncio.sleep(0.1)
                if health is None:
                    raise SystemExit("the demo seller did not start")
                body = health.json()
                kid_matches = body["private402"]["kid"] == key.kid
                print("healthz", health.status_code, body["status"], "kid_matches", kid_matches)
                plain = await http.post("/echo?z=1", json={"hello": "plain"})
                print("plaintext POST", plain.status_code, plain.headers["content-type"], plain.json()["json"])
                sealed = seal_request(
                    key.info,
                    "POST",
                    "/p/demo/echo?z=1",
                    InnerMessage(body=b'{"hello":"private"}', content_type="application/json"),
                )
                enc = await http.post(
                    "/echo?z=1",
                    content=sealed.envelope,
                    headers={
                        "x-kasgate-encrypted": "1",
                        "x-kasgate-request-target": "/p/demo/echo?z=1",
                        "content-type": "application/kasgate-encrypted+json",
                    },
                )
                on_wire = b"private" in enc.content
                print("private POST wire", enc.status_code, enc.headers["content-type"], "plaintext_on_wire", on_wire)
                decrypted = json.loads(open_response(sealed, enc.status_code, enc.content).body)["json"]
                print("private POST decrypted", decrypted)
        finally:
            proc.terminate()
            proc.wait(5)


asyncio.run(main())
