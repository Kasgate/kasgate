"""KasRelay: a minimal REST front for a kaspad node (kasrelay-v1, section A)."""

import asyncio
import hmac
import json
import logging
import re
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import TypeAdapter, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings
from app.private402 import SellerKey
from app.private_hook import Private402Hook
from app.ratelimit import TokenBucket
from app.wrpc import (
    UpstreamError,
    UpstreamRejected,
    UpstreamTimeout,
    WebsocketWrpcClient,
    WrpcClient,
)

SECRET_HEADER = b"x-kasgate-origin-secret"
MAX_TX_BODY = 100 * 1024
MAX_UTXOS = 1000
HASH_RE = r"^[0-9a-f]{64}$"
BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
ADDRESS_RE = re.compile(rf"^(kaspa|kaspatest):[{BECH32}]{{40,90}}$")
TX_RATE_PATH = "/v1/tx/submit"
ROUTES = {
    ("GET", "/v1/info"),
    ("GET", "/v1/fee-estimate"),
    ("POST", TX_RATE_PATH),
}
_OBJECT = TypeAdapter(dict[str, Any])


def _json(status: int, error: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status, headers=headers)


def _route_known(method: str, path: str) -> bool:
    if (method, path) in ROUTES:
        return True
    return method == "GET" and (path.startswith("/v1/blocks/") or path.startswith("/v1/utxos/"))


def _path_ok(raw_path: bytes) -> bool:
    if b"%" in raw_path or b"\\" in raw_path or b"//" in raw_path:
        return False
    decoded = unquote(raw_path.decode("latin-1"))
    return ".." not in decoded and "//" not in decoded


class Gate:
    """Auth, path hygiene, method allowlist and rate limits, in that order."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self._secret = settings.origin_secret.get_secret_value().encode()
        self._tx_enabled = settings.enable_tx_submit
        self._global = TokenBucket(settings.rate_per_second, settings.rate_burst)
        self._tx = TokenBucket(settings.tx_submit_rate_per_second, settings.tx_submit_burst)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        provided = dict(scope["headers"]).get(SECRET_HEADER, b"")
        if not hmac.compare_digest(provided, self._secret):
            await _json(401, "unauthorized")(scope, receive, send)
            return
        method: str = scope["method"]
        path: str = scope["path"]
        raw: bytes = scope.get("raw_path") or path.encode()
        raw = raw.split(b"?", 1)[0]
        if (
            not _path_ok(raw)
            or not _route_known(method, path)
            or (path == TX_RATE_PATH and not self._tx_enabled)
        ):
            await _json(404, "not_found")(scope, receive, send)
            return
        wait = self._global.retry_after()
        if path == TX_RATE_PATH:
            wait = max(wait, self._tx.retry_after())
        if wait > 0:
            retry = str(max(1, int(wait) + 1))
            await _json(429, "rate_limited", {"Retry-After": retry})(scope, receive, send)
            return
        self._global.consume()
        if path == TX_RATE_PATH:
            self._tx.consume()
        await self.app(scope, receive, send)


def create_app(
    settings: Settings | None = None,
    client: WrpcClient | None = None,
    private_key: SellerKey | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    key = private_key
    if key is None and cfg.private402_key_file is not None:
        key = SellerKey.from_file(cfg.private402_key_file)
    wrpc: WrpcClient = client or WebsocketWrpcClient(
        cfg.kaspad_wrpc_url, cfg.upstream_timeout_seconds
    )
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, __: RequestValidationError) -> JSONResponse:
        return _json(422, "invalid_request")

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _json(404, "not_found")

    @app.exception_handler(UpstreamTimeout)
    async def _timeout(_: Request, __: UpstreamTimeout) -> JSONResponse:
        return _json(504, "upstream_timeout")

    @app.exception_handler(UpstreamRejected)
    async def _rejected(_: Request, __: UpstreamRejected) -> JSONResponse:
        return _json(400, "rpc_rejected")

    @app.exception_handler(UpstreamError)
    async def _upstream(_: Request, __: UpstreamError) -> JSONResponse:
        return _json(502, "upstream_error")

    def _no_query(request: Request) -> JSONResponse | None:
        return _json(422, "invalid_request") if request.query_params else None

    @app.get("/v1/info")
    async def info(request: Request) -> Response:
        if (bad := _no_query(request)) is not None:
            return bad
        server, dag = await asyncio.gather(
            wrpc.call("getServerInfo", {}), wrpc.call("getBlockDagInfo", {})
        )
        return JSONResponse(
            {
                "isSynced": server.get("isSynced"),
                "virtualDaaScore": dag.get("virtualDaaScore", server.get("virtualDaaScore")),
                "networkId": server.get("networkId", dag.get("networkName")),
                "version": server.get("serverVersion"),
            }
        )

    @app.get("/v1/blocks/{block_hash}")
    async def block(request: Request, block_hash: str = Path(pattern=HASH_RE)) -> Response:
        if (bad := _no_query(request)) is not None:
            return bad
        res = await wrpc.call("getBlock", {"hash": block_hash, "includeTransactions": True})
        return JSONResponse(res)

    @app.get("/v1/utxos/{address}")
    async def utxos(request: Request, address: str = Path(max_length=120)) -> Response:
        if (bad := _no_query(request)) is not None:
            return bad
        if not ADDRESS_RE.match(address) or not address.startswith(cfg.address_prefix + ":"):
            return _json(422, "invalid_request")
        res = await wrpc.call("getUtxosByAddresses", {"addresses": [address]})
        entries = res.get("entries")
        if isinstance(entries, list):
            res = {**res, "entries": entries[:MAX_UTXOS]}
        return JSONResponse(res)

    @app.get("/v1/fee-estimate")
    async def fee_estimate(request: Request) -> Response:
        if (bad := _no_query(request)) is not None:
            return bad
        return JSONResponse(await wrpc.call("getFeeEstimate", {}))

    @app.post("/v1/tx/submit")
    async def submit(request: Request) -> Response:
        if (bad := _no_query(request)) is not None:
            return bad
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_TX_BODY):
            return _json(413, "body_too_large")
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_TX_BODY:
                return _json(413, "body_too_large")
        try:
            tx = _OBJECT.validate_python(json.loads(body))
        except (ValueError, ValidationError):
            return _json(422, "invalid_request")
        res = await wrpc.call("submitTransaction", {"transaction": tx, "allowOrphan": False})
        return JSONResponse(res)

    # Gate (auth, path, method, rate limit) runs first; then the Private 402 hook opens encrypted
    # requests so the routes, and kaspad behind them, see plaintext.
    app.add_middleware(Private402Hook, key=key)
    app.add_middleware(Gate, settings=cfg)
    if key is not None:
        logging.getLogger("kasrelay.private402").info("private402: enabled, kid=%s", key.kid)
    return app
