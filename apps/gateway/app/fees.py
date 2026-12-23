"""Fee schedule v2 (Milestone F2-4 active): KasGate Pay, 402 proxy (GateKeeper), KasRelay and dual-rate 402 handshake.

Approved schedule:

* KasGate Pay: 0.75 % (75 bps) code default, minimum fee output 0.2 KAS whenever bps > 0. `PLATFORM_FEE_BPS=0` is the
  launch tier: zero fee and no fee output (never the 0.2 KAS minimum). Direct L1 applies at >= 26.67 KAS (where
  0.75 % equals the 0.2 KAS minimum); below that a Pay payment routes through vault / voucher at 0.75 %.
* 402 proxy (GateKeeper): 1.0 % (100 bps) of metered spend, minimum fee output 0.2 KAS. Direct L1 applies at
  >= 20 KAS (where 1.0 % equals 0.2 KAS); calls below 20 KAS route through vault / voucher.
* KasRelay (`kaspa-node` role endpoints): 1.5 % (150 bps) of metered spend, minimum fee output 0.2 KAS. Direct L1
  applies at >= 20 KAS; calls below 20 KAS route through vault / voucher.
* Minimum vault close: 0.41 KAS. L1 network fees are passed through at cost and never marked up.

Dual-rate 402 handshake (no user-agent sniffing). A client opts into fee version 2 with the explicit request header
`X-KasGate-Fee-Version: 2`. The 402 challenge is then priced at 100 bps for standard endpoints (or 150 bps for
`kaspa-node` KasRelay endpoints) and carries `extra.feeVersion = 2` and `extra.feeBps`, and the response carries
`X-KasGate-Fee-Version: 2`. Without the header (or with `1`) a testnet-10 gateway answers with the exact legacy
150 bps challenge shape. The v1 fallback retires two weeks after the v2 SDKs are published on testnet-10 (target
2026-12-31). Mainnet is v2-only: every challenge carries fee version 2 and the v1 fallback does not exist there.
"""

import json
from collections.abc import Iterable
from contextvars import ContextVar
from typing import Final, Literal

from starlette.types import ASGIApp, Message, Receive, Scope, Send

FeeVersion = Literal[1, 2]

HEADER_FEE_VERSION: Final = "X-KasGate-Fee-Version"
FEE_VERSION_V1: Final = 1
FEE_VERSION_V2: Final = 2
X402_FEE_BPS_V1: Final = 150
"""Legacy 402 rate (fee version 1, testnet-10 only, retiring 2026-12-31)."""
X402_FEE_BPS_V2: Final = 100
"""GateKeeper / 402 rate (fee version 2): 1.0 % of metered spend."""
X402_FEE_BPS_MAX: Final = 150
"""Upper bound clients accept for an advertised `feeBps` (fail closed outside 0..150)."""
X402_DIRECT_L1_MIN_SOMPI: Final = 2_000_000_000
"""20 KAS: 402 calls at or above this go direct L1; below it they route through vault / voucher."""
PAY_FEE_BPS_DEFAULT: Final = 75
"""KasGate Pay code default: 0.75 %."""
PAY_DIRECT_L1_MIN_SOMPI: Final = 2_667_000_000
"""26.67 KAS: the smallest gross at which ceil(0.75 %) reaches the 0.2 KAS minimum fee output."""
FEE_MIN_SOMPI: Final = 20_000_000
"""Minimum fee output (0.2 KAS) whenever bps > 0."""
MIN_VAULT_CLOSE_SOMPI: Final = 41_000_000
"""0.41 KAS: the smallest settled amount the gateway reports as closable for a vault / channel."""
KASRELAY_ROLE: Final = "kaspa-node"
"""Endpoint agent role that activates KasRelay 1.5 % billing and challenge/receipt extensions."""
KASRELAY_FEE_BPS: Final = 150
"""KasRelay platform fee (Milestone F2-4): 1.5 % of metered spend, 0.2 KAS minimum fee output."""
KASRELAY_DIRECT_L1_MIN_SOMPI: Final = X402_DIRECT_L1_MIN_SOMPI
"""20 KAS: KasRelay calls at or above this go direct L1; below it they route through vault / voucher."""
KASRELAY_FEE_BPS_PLACEHOLDER: Final = KASRELAY_FEE_BPS
"""Backward-compatible alias for KASRELAY_FEE_BPS."""
V1_FALLBACK_RETIREMENT_DATE: Final = "2026-12-31"
"""Target date to remove the 150 bps v1 fallback (two weeks after the v2 SDKs publish on testnet-10)."""
MAINNET_NETWORK: Final = "kaspa:mainnet"

_fee_version: ContextVar[FeeVersion] = ContextVar("kasgate_fee_version", default=FEE_VERSION_V1)


def is_kasrelay_endpoint(agent_roles: Iterable[str] | None) -> bool:
    """True when an endpoint advertises the `kaspa-node` KasRelay agent role."""
    if agent_roles is None:
        return False
    return KASRELAY_ROLE in agent_roles


def parse_fee_version(raw: str | None, network: str) -> FeeVersion | None:
    """The effective fee version for one request, or None when the header value is not supported.

    Mainnet is v2-only: it answers 2 for an absent, `1` or `2` header. Testnet-10 answers 1 for an absent header.
    """
    if raw is None:
        return FEE_VERSION_V2 if network == MAINNET_NETWORK else FEE_VERSION_V1
    value = raw.strip()
    if value == "2":
        return FEE_VERSION_V2
    if value == "1":
        return FEE_VERSION_V2 if network == MAINNET_NETWORK else FEE_VERSION_V1
    return None


def current_fee_version() -> FeeVersion:
    """The fee version of the request being served (v2 on mainnet regardless of the request)."""
    from app.config import get_settings

    if get_settings().kaspa_network == MAINNET_NETWORK:
        return FEE_VERSION_V2
    return _fee_version.get()


def set_fee_version(version: FeeVersion) -> object:
    """Set the fee version for the current context (tests and background callers); returns a reset token."""
    return _fee_version.set(version)


def x402_fee_bps(version: FeeVersion | None = None) -> int:
    """402 proxy rate for `version` (default: the current request's)."""
    effective = current_fee_version() if version is None else version
    return X402_FEE_BPS_V2 if effective == FEE_VERSION_V2 else X402_FEE_BPS_V1


def kasrelay_fee_bps() -> int:
    """KasRelay platform fee rate (Milestone F2-4): 150 bps (1.5 %)."""
    return KASRELAY_FEE_BPS


def endpoint_x402_fee_bps(
    agent_roles: Iterable[str] | None = None,
    version: FeeVersion | None = None,
) -> int:
    """Effective 402 fee rate for an endpoint: 150 bps for KasRelay (`kaspa-node`), else standard 402 rate."""
    if is_kasrelay_endpoint(agent_roles):
        return KASRELAY_FEE_BPS
    return x402_fee_bps(version)


def percentage_fee_sompi(amount_sompi: int, fee_bps: int, min_sompi: int) -> int:
    """`max(ceil(amount * bps / 10_000), min)` when bps > 0; exactly 0 when bps == 0 (no fee output)."""
    if amount_sompi <= 0:
        raise ValueError("amount_sompi must be positive")
    if fee_bps < 0:
        raise ValueError("fee_bps must be >= 0")
    if fee_bps == 0:
        return 0
    return max((amount_sompi * fee_bps + 9_999) // 10_000, min_sompi)


def pay_fee_sompi(amount_sompi: int, fee_bps: int, min_sompi: int) -> int:
    """KasGate Pay fee with the small-payment waiver: exactly ceil(amount * bps / 10_000) when that reaches the
    minimum fee output (from 26.67 KAS at 75 bps with the 0.2 KAS floor), otherwise 0 (fee waived, no treasury
    output: 100 % goes to the merchant or the swap deposit). Also 0 when bps == 0 (launch tier)."""
    if amount_sompi <= 0:
        raise ValueError("amount_sompi must be positive")
    if fee_bps < 0:
        raise ValueError("fee_bps must be >= 0")
    if fee_bps == 0:
        return 0
    pct = (amount_sompi * fee_bps + 9_999) // 10_000
    return pct if pct >= min_sompi else 0


def pay_settlement_route(gross_sompi: int) -> Literal["direct_l1", "vault_voucher"]:
    """KasGate Pay routing: direct L1 at >= 26.67 KAS, vault / voucher below it."""
    return "direct_l1" if gross_sompi >= PAY_DIRECT_L1_MIN_SOMPI else "vault_voucher"


def x402_settlement_route(total_sompi: int) -> Literal["direct_l1", "vault_voucher"]:
    """402 routing: direct L1 at >= 20 KAS, vault / voucher below it."""
    return "direct_l1" if total_sompi >= X402_DIRECT_L1_MIN_SOMPI else "vault_voucher"


def kasrelay_settlement_route(
    total_sompi: int,
    *,
    prepaid_only: bool = False,
) -> Literal["direct-l1", "vault"]:
    """KasRelay settlement route: `direct-l1` at >= 20 KAS (unless prepaid-only), `vault` below it."""
    if prepaid_only or total_sompi < KASRELAY_DIRECT_L1_MIN_SOMPI:
        return "vault"
    return "direct-l1"


class FeeVersionMiddleware:
    """Pure ASGI middleware: resolves `X-KasGate-Fee-Version` once per HTTP request into the fee-version context.

    An unsupported header value is refused with 400 `unsupported_fee_version`. When the effective version is 2 the
    response carries `X-KasGate-Fee-Version: 2`; a v1 response is left exactly as before.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        from app.config import get_settings

        raw: str | None = None
        wanted = HEADER_FEE_VERSION.lower().encode("latin-1")
        for name, value in scope.get("headers", []):
            if name.lower() == wanted:
                raw = value.decode("latin-1")
                break
        version = parse_fee_version(raw, get_settings().kaspa_network)
        if version is None:
            body = json.dumps(
                {
                    "error": "unsupported_fee_version",
                    "message": f"{HEADER_FEE_VERSION} must be 1 or 2",
                }
            ).encode("utf-8")
            await send(
                {
                    "type": "http.response.start",
                    "status": 400,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return
        token = _fee_version.set(version)
        try:
            if version != FEE_VERSION_V2:
                await self.app(scope, receive, send)
                return

            async def send_with_version(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    headers.append((HEADER_FEE_VERSION.encode("latin-1"), b"2"))
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, receive, send_with_version)
        finally:
            _fee_version.reset(token)
