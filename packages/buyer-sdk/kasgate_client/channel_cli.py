"""`kasgate-channel close --channel-id <id> --network testnet-10 [--gateway URL]`

Secrets are never taken from argv: the merchant signing key is read ONLY from the file named by
`KASGATE_MERCHANT_KEY_FILE`, the merchant API key (needed to read the voucher) only from `KASGATE_API_KEY`, the
gateway defaults to `KASGATE_GATEWAY_URL` (then http://localhost:8000). Unknown options are refused without being
echoed, so a mistyped `--key ...` cannot leak into a terminal log.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Sequence
from typing import Any, NoReturn

from .channel_merchant import (
    API_KEY_ENV,
    INSECURE_KEY_FILE_ENV,
    KEY_FILE_ENV,
    ChannelMerchant,
)
from .exceptions import ChannelNetworkError, KasGateError

DEFAULT_GATEWAY = "http://localhost:8000"
GATEWAY_ENV = "KASGATE_GATEWAY_URL"
ALLOW_MAINNET_ENV = "KASGATE_ALLOW_MAINNET"
_TRUE = {"1", "true", "yes", "on"}
_ID_RE = re.compile(r"^[0-9a-f]{64}$")


class _Parser(argparse.ArgumentParser):
    def error(
        self, message: str
    ) -> NoReturn:  # never echo argv: it could contain a secret
        self.exit(
            2,
            f"{self.prog}: invalid arguments (see --help; keys are read from {KEY_FILE_ENV} only)\n",
        )


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="kasgate-channel",
        description="KasGate channel merchant tools (testnet-10).",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    close = sub.add_parser(
        "close",
        help="close a channel with the latest voucher, signing locally",
        description=(
            "Close a channel with the latest voucher, signing locally. NOTE: when less than 0.22 KAS remains "
            "(a 2-output close) the whole remainder goes to the miner, above max_miner_fee (contract-legal); "
            "the JSON output then has dust_to_miner=true and a warning is printed."
        ),
    )
    close.add_argument(
        "--channel-id", required=True, help="channel id (= covenant id, 64 hex)"
    )
    close.add_argument(
        "--network", required=True, help="testnet-10 (mainnet is refused)"
    )
    close.add_argument(
        "--gateway",
        default=None,
        help=f"gateway base URL (default ${GATEWAY_ENV} or {DEFAULT_GATEWAY})",
    )
    return parser


async def _run(
    channel_id: str,
    network: str,
    gateway: str,
    key_file: str,
    api_key: str,
    insecure: bool,
) -> dict[str, Any]:
    async with ChannelMerchant(
        gateway,
        api_key,
        merchant_key_file=key_file,
        network=network,
        allow_mainnet=os.environ.get(ALLOW_MAINNET_ENV, "").lower() in _TRUE,
        allow_insecure_key_file=insecure,
    ) as merchant:
        result = await merchant.close(channel_id)
    return {
        "channel_id": result.channel_id,
        "close_txid": result.txid,
        "outputs": result.outputs,
        "sequence": result.sequence,
        "settled_sompi": result.settled_sompi,
        "merchant_sompi": result.merchant_sompi,
        "treasury_fee_sompi": result.treasury_fee_sompi,
        "buyer_change_sompi": result.buyer_change_sompi,
        "miner_fee_sompi": result.miner_fee_sompi,
        "dust_to_miner": result.dust_to_miner,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if not _ID_RE.match(args.channel_id):
        print(
            "kasgate-channel: --channel-id must be 64 lowercase hex characters",
            file=sys.stderr,
        )
        return 2
    key_file = os.environ.get(KEY_FILE_ENV, "")
    if not key_file:
        print(
            f"kasgate-channel: set {KEY_FILE_ENV} to the path of the merchant key file",
            file=sys.stderr,
        )
        return 2
    api_key = os.environ.get(API_KEY_ENV, "")
    if not api_key:
        print(
            f"kasgate-channel: set {API_KEY_ENV} to the merchant API key",
            file=sys.stderr,
        )
        return 2
    gateway = args.gateway or os.environ.get(GATEWAY_ENV) or DEFAULT_GATEWAY
    insecure = os.environ.get(INSECURE_KEY_FILE_ENV, "").lower() in _TRUE
    try:
        out = asyncio.run(
            _run(args.channel_id, args.network, gateway, key_file, api_key, insecure)
        )
    except ChannelNetworkError as exc:
        print(f"kasgate-channel: {exc}", file=sys.stderr)
        return 3
    except KasGateError as exc:
        print(f"kasgate-channel: {exc}", file=sys.stderr)
        return 1
    if out.get("dust_to_miner"):
        print(
            f"kasgate-channel: warning: the whole remainder ({out['miner_fee_sompi']} sompi) went to the miner "
            "(2-output close, above max_miner_fee)",
            file=sys.stderr,
        )
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
