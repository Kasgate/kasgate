"""kaspad wRPC JSON client (one short-lived websocket per call)."""

import asyncio
import json
from typing import Any, Protocol

import websockets


class UpstreamError(Exception):
    """kaspad returned an error or an unusable reply."""


class UpstreamRejected(Exception):
    """kaspad answered with an rpc error."""


class UpstreamTimeout(Exception):
    """kaspad did not reply in time."""


class WrpcClient(Protocol):
    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]: ...


class WebsocketWrpcClient:
    def __init__(self, url: str, timeout: float) -> None:
        self._url = url
        self._timeout = timeout

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            async with asyncio.timeout(self._timeout):
                async with websockets.connect(self._url, max_size=8 * 1024 * 1024) as ws:
                    await ws.send(json.dumps({"id": 1, "method": method, "params": params}))
                    raw = await ws.recv()
        except TimeoutError as exc:
            raise UpstreamTimeout from exc
        except (OSError, websockets.WebSocketException) as exc:
            raise UpstreamError from exc
        try:
            msg = json.loads(raw)
        except ValueError as exc:
            raise UpstreamError from exc
        if not isinstance(msg, dict):
            raise UpstreamError
        if msg.get("error") is not None:
            raise UpstreamRejected
        result = msg.get("params")
        if not isinstance(result, dict):
            raise UpstreamError
        return result
