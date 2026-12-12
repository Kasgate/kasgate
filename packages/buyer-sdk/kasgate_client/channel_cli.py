"""`kasgate-channel close --channel-id <id> --network testnet-10 [--gateway URL]`   (merchant)
`kasgate-channel register --channel-id <id> --network testnet-10 [--gateway URL] [--state-dir DIR] [--funding-txid ID]`
`kasgate-channel refund --channel-id <id> --network testnet-10 [--state-dir DIR]`   (buyer; key file in
`KASGATE_BUYER_KEY_FILE`; `register` broadcasts nothing, `refund` broadcasts the refund transaction)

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

from .channel_buyer import ChannelBuyer
from .channel_merchant import (
    API_KEY_ENV,
    INSECURE_KEY_FILE_ENV,
    KEY_FILE_ENV,
    ChannelMerchant,
    read_key_file,
)
from .exceptions import ChannelNetworkError, ChannelStateError, KasGateError

DEFAULT_GATEWAY = "http://localhost:8000"
GATEWAY_ENV = "KASGATE_GATEWAY_URL"
ALLOW_MAINNET_ENV = "KASGATE_ALLOW_MAINNET"
BUYER_KEY_FILE_ENV = "KASGATE_BUYER_KEY_FILE"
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
        description="KasGate channel merchant tools (testnet-10; mainnet needs KASGATE_ALLOW_MAINNET=1).",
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
        "--network",
        required=True,
        help=f"testnet-10 (mainnet is refused unless {ALLOW_MAINNET_ENV}=1 before the mainnet cutover)",
    )
    close.add_argument(
        "--gateway",
        default=None,
        help=f"gateway base URL (default ${GATEWAY_ENV} or {DEFAULT_GATEWAY})",
    )
    for name, text in (
        (
            "register",
            "register an already-funded channel with the gateway and repair the local outpoint",
        ),
        ("refund", "refund a channel to the buyer wallet once its timeout has passed"),
    ):
        buyer = sub.add_parser(
            name,
            help=text,
            description=f"{text} (buyer key from ${BUYER_KEY_FILE_ENV})",
        )
        buyer.add_argument("--channel-id", required=True)
        buyer.add_argument("--network", required=True)
        buyer.add_argument("--gateway", default=None)
        buyer.add_argument("--state-dir", default=None)
        if name == "register":
            buyer.add_argument("--funding-txid", default=None)
    return parser


async def _run_buyer(
    args: argparse.Namespace, gateway: str, key_file: str, insecure: bool
) -> dict[str, Any]:
    async with ChannelBuyer(
        read_key_file(key_file, allow_insecure=insecure),
        gateway,
        network=args.network,
        allow_mainnet=os.environ.get(ALLOW_MAINNET_ENV, "").lower() in _TRUE,
        state_dir=args.state_dir,
    ) as buyer:
        if args.command == "register":
            record = await buyer.register(args.channel_id, args.funding_txid)
            return {
                "channel_id": record.covenant_id,
                "funding_txid": record.funding_txid,
                "output_index": record.output_index,
                "open_daa": record.open_daa,
                "status": record.status,
            }
        txid = await buyer.refund(args.channel_id)
        plan = buyer.last_refund
        if plan is None:
            raise ChannelStateError("refund finished without a recorded fee plan")
        return {
            "channel_id": args.channel_id,
            "refund_txid": txid,
            "status": "refunded",
            "fee_sompi": plan.fee_sompi,
            "feerate": plan.feerate,
        }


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
        "fee_sompi": result.miner_fee_sompi,
        "feerate": result.feerate,
    }


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    if not _ID_RE.match(args.channel_id):
        print(
            "kasgate-channel: --channel-id must be 64 lowercase hex characters",
            file=sys.stderr,
        )
        return 2
    if args.command in ("register", "refund"):
        funding_txid = getattr(args, "funding_txid", None)
        if funding_txid is not None and not _ID_RE.match(funding_txid):
            print(
                "kasgate-channel: --funding-txid must be 64 lowercase hex characters",
                file=sys.stderr,
            )
            return 2
        buyer_key_file = os.environ.get(BUYER_KEY_FILE_ENV, "")
        if not buyer_key_file:
            print(
                f"kasgate-channel: set {BUYER_KEY_FILE_ENV} to the path of the buyer key file",
                file=sys.stderr,
            )
            return 2
        gateway = args.gateway or os.environ.get(GATEWAY_ENV) or DEFAULT_GATEWAY
        insecure = os.environ.get(INSECURE_KEY_FILE_ENV, "").lower() in _TRUE
        try:
            print(
                json.dumps(
                    asyncio.run(_run_buyer(args, gateway, buyer_key_file, insecure)),
                    sort_keys=True,
                )
            )
        except ChannelNetworkError as exc:
            print(f"kasgate-channel: {exc}", file=sys.stderr)
            return 3
        except KasGateError as exc:
            print(f"kasgate-channel: {exc}", file=sys.stderr)
            return 1
        return 0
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
