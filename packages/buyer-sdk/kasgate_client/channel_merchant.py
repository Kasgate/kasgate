"""Merchant side of kasgate-channels-v1 (testnet-10; mainnet behind `allow_mainnet=True`): close a channel locally with the merchant's own key.

`ChannelMerchant.close(channel_id)` fetches the latest voucher (`GET /v1/merchant/channels/{id}/latest`, merchant API
key), verifies its signature and amounts, builds the close transaction per the contract's output rule, signs it with
the merchant key on this machine and broadcasts it to a Kaspa node. The gateway never receives the key or the
transaction.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx
from pydantic import ValidationError
from typing_extensions import Self

from .channel_chain import (
    ChannelChain,
    ClosePlan,
    KaspaRpcChain,
    build_close_tx,
    entry_amount,
    entry_covenant_id,
    find_entry,
)
from .channel_protocol import (
    CLOSE_FEE_BPS_BY_SOURCE,
    MAX_MINER_FEE_SOMPI,
    ChannelLatest,
    ChannelParams,
    Voucher,
    channel_address,
    closable,
    close_fee_bps_of,
    expected_script_public_key,
    parse_private_key_hex,
    resolve_network,
    spk_hex_of_entry,
    verify_params,
    verify_voucher,
    xonly_pubkey_hex,
)
from .exceptions import (
    ChannelNotClosableError,
    ChannelProtocolError,
    ChannelSnapshotMissingError,
    ChannelStateError,
    ConfigurationError,
    error_details,
)

LATEST_PATH: Final = "/v1/merchant/channels/{channel_id}/latest"
PARAMS_PATH: Final = "/v1/channels/params"
KEY_FILE_ENV: Final = "KASGATE_MERCHANT_KEY_FILE"
API_KEY_ENV: Final = "KASGATE_API_KEY"
INSECURE_KEY_FILE_ENV: Final = "KASGATE_ALLOW_INSECURE_KEY_FILE"
DEFAULT_HTTP_TIMEOUT: Final = 30.0


def read_key_file(path: str | os.PathLike[str], *, allow_insecure: bool = False) -> str:
    """Hex private key from a regular file that is not readable by group/others (unless explicitly downgraded)."""
    file = Path(path).expanduser()
    try:
        info = file.stat()
    except OSError as exc:
        raise ConfigurationError(f"cannot read the merchant key file {file}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ConfigurationError("the merchant key file must be a regular file")
    if info.st_mode & 0o077 and not allow_insecure:
        raise ConfigurationError(
            f"the merchant key file {file} is accessible by group/others; chmod 600 it "
            f"(or set {INSECURE_KEY_FILE_ENV}=1)"
        )
    return file.read_text().strip()


@dataclass(frozen=True)
class CloseResult:
    channel_id: str
    txid: str
    outputs: int
    settled_sompi: int
    sequence: int
    merchant_sompi: int
    treasury_fee_sompi: int
    buyer_change_sompi: int
    miner_fee_sompi: int
    feerate: int

    @property
    def dust_to_miner(self) -> bool:
        """A 2-output close sent the whole remainder to the miner, above the contract's max_miner_fee."""
        return self.miner_fee_sompi > MAX_MINER_FEE_SOMPI


class ChannelMerchant:
    def __init__(
        self,
        gateway_url: str,
        api_key: str,
        *,
        merchant_key_file: str | os.PathLike[str] | None = None,
        merchant_private_key_hex: str | None = None,
        network: str = "testnet-10",
        allow_mainnet: bool = False,
        allow_insecure_key_file: bool = False,
        rpc_url: str | None = None,
        chain: ChannelChain | None = None,
        http_client: httpx.AsyncClient | None = None,
        http_timeout: float = DEFAULT_HTTP_TIMEOUT,
    ) -> None:
        self.network = resolve_network(network, allow_mainnet=allow_mainnet)
        # Only reachable for mainnet after the explicit opt-in above.
        self._allow_mainnet = self.network == "mainnet"
        if (merchant_key_file is None) == (merchant_private_key_hex is None):
            raise ConfigurationError(
                "pass exactly one of merchant_key_file and merchant_private_key_hex"
            )
        key_hex = (
            read_key_file(merchant_key_file, allow_insecure=allow_insecure_key_file)
            if merchant_key_file is not None
            else str(merchant_private_key_hex)
        )
        self._key = parse_private_key_hex(key_hex)
        if not api_key:
            raise ConfigurationError("a merchant API key is required to read vouchers")
        self._api_key = api_key
        self._gateway = gateway_url.rstrip("/")
        self._chain = (
            chain if chain is not None else KaspaRpcChain(rpc_url, network=self.network)
        )
        self._own_chain = chain is None
        self._http = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(timeout=http_timeout)
        )
        self._own_http = http_client is None

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()
        if self._own_chain:
            await self._chain.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _latest(self, channel_id: str) -> ChannelLatest:
        response = await self._http.get(
            f"{self._gateway}{LATEST_PATH.format(channel_id=channel_id)}",
            headers={"Authorization": f"Bearer {self._api_key}"},
        )
        if response.status_code != 200:
            code, message = error_details(response)
            raise ChannelProtocolError(
                f"GET latest voucher failed ({response.status_code} {code}): {message}"
            )
        try:
            return ChannelLatest.model_validate_json(response.content)
        except ValidationError as exc:
            raise ChannelProtocolError(
                f"malformed latest-voucher answer: {exc.error_count()} errors"
            ) from exc

    async def _params(self, slug: str) -> ChannelParams:
        response = await self._http.get(
            f"{self._gateway}{PARAMS_PATH}", params={"slug": slug}
        )
        if response.status_code != 200:
            code, message = error_details(response)
            raise ChannelProtocolError(
                f"GET {PARAMS_PATH} failed ({response.status_code} {code}): {message}"
            )
        try:
            params = ChannelParams.model_validate_json(response.content)
        except ValidationError as exc:
            raise ChannelProtocolError(
                f"malformed channel params: {exc.error_count()} errors"
            ) from exc
        verify_params(params, network=self.network, allow_mainnet=self._allow_mainnet)
        return params

    async def plan_close(self, channel_id: str) -> tuple[ClosePlan, Voucher]:
        """Everything `close` does except broadcasting."""
        latest = await self._latest(channel_id)
        channel = latest.channel
        if channel.channel_id != channel_id or channel.covenant_id != channel_id:
            raise ChannelProtocolError("gateway answered for a different channel")
        if channel.status != "open":
            raise ChannelNotClosableError(f"channel {channel_id} is {channel.status}")
        if latest.voucher is None or latest.voucher.sequence < 1:
            raise ChannelNotClosableError("the channel has no accepted voucher yet")
        raw = latest.voucher
        if raw.covenant_id != channel_id:
            raise ChannelProtocolError("voucher belongs to another covenant")
        if (
            raw.sequence != channel.last_sequence
            or raw.settled_sompi != channel.last_settled_sompi
        ):
            raise ChannelProtocolError(
                "voucher does not match the channel's last sequence and settled amount"
            )
        if raw.settled_sompi > channel.capacity_sompi:
            raise ChannelProtocolError("voucher settles more than the channel capacity")
        voucher = Voucher(
            covenant_id=raw.covenant_id,
            sequence=raw.sequence,
            settled_sompi=raw.settled_sompi,
            sig=raw.sig,
        )
        if not verify_voucher(
            voucher,
            channel.buyer_pubkey,
            network=self.network,
            allow_mainnet=self._allow_mainnet,
        ):
            raise ChannelProtocolError(
                "voucher signature does not verify against the buyer key"
            )
        if channel.merchant_pubkey is None or channel.script_public_key is None:
            raise ChannelSnapshotMissingError(
                "the gateway did not return merchant_pubkey and script_public_key for this channel; "
                "refusing to close from live params"
            )
        # Compile from the channel's snapshot (merchant_pubkey, timeout_daa, buyer_pubkey). Only the treasury address
        # comes from the params endpoint (it is not snapshotted); the SPK assertions below pin it.
        live = await self._params(channel.slug)
        if xonly_pubkey_hex(self._key) != channel.merchant_pubkey:
            raise ChannelStateError(
                "the merchant key does not belong to this channel's merchant_pubkey"
            )
        # The live params pin the covenant new channels open on (1.0 % close fee). A channel opened earlier on the
        # 1.5 % covenant keeps that script: try the live source first, then the other pinned source, and close with
        # whichever reproduces the snapshot script_public_key byte for byte (and at that covenant's fee rate).
        sources = [live.source_sha256] + [
            sha for sha in CLOSE_FEE_BPS_BY_SOURCE if sha != live.source_sha256
        ]
        params: ChannelParams | None = None
        compiled_spk = ""
        for source_sha256 in sources:
            candidate = live.model_copy(
                update={
                    "merchant_pubkey": channel.merchant_pubkey,
                    "timeout_daa": channel.timeout_daa,
                    "source_sha256": source_sha256,
                }
            )
            verify_params(
                candidate, network=self.network, allow_mainnet=self._allow_mainnet
            )
            spk = expected_script_public_key(
                candidate, channel.buyer_pubkey, allow_mainnet=self._allow_mainnet
            ).hex()
            if spk == channel.script_public_key:
                params, compiled_spk = candidate, spk
                break
        if params is None:
            raise ChannelProtocolError(
                "script compiled from the channel snapshot differs from its script_public_key"
            )
        if not closable(voucher.settled_sompi, close_fee_bps_of(params)):
            raise ChannelNotClosableError(
                f"settled {voucher.settled_sompi} sompi is below the close threshold (0.4 KAS)"
            )
        address = channel_address(
            params, channel.buyer_pubkey, allow_mainnet=self._allow_mainnet
        )
        entry = find_entry(
            await self._chain.utxos(address),
            channel.funding_tx_id,
            channel.output_index,
        )
        if entry is None:
            raise ChannelStateError(
                f"channel UTXO {channel.funding_tx_id}:{channel.output_index} not found at {address}"
            )
        if spk_hex_of_entry(entry["utxoEntry"]["scriptPublicKey"]) != compiled_spk:
            raise ChannelProtocolError(
                "on-chain channel UTXO script differs from the snapshot script_public_key"
            )
        if (
            entry_covenant_id(entry) != channel_id
            or entry_amount(entry) != channel.capacity_sompi
        ):
            raise ChannelProtocolError(
                "on-chain channel UTXO differs from the gateway's record"
            )
        plan = build_close_tx(
            entry,
            channel,
            voucher,
            params,
            self._key,
            await self._chain.feerate(),
            allow_mainnet=self._allow_mainnet,
        )
        return plan, voucher

    async def close(self, channel_id: str) -> CloseResult:
        """Fetch the latest voucher, verify it, build + sign the close locally and broadcast it."""
        plan, voucher = await self.plan_close(channel_id)
        txid = await self._chain.submit(plan.tx)
        if txid != plan.tx_id:
            raise ChannelProtocolError(
                "node returned a different transaction id than the one signed"
            )
        return CloseResult(
            channel_id=channel_id,
            txid=txid,
            outputs=plan.outputs,
            settled_sompi=voucher.settled_sompi,
            sequence=voucher.sequence,
            merchant_sompi=plan.merchant_sompi,
            treasury_fee_sompi=plan.treasury_fee_sompi,
            buyer_change_sompi=plan.buyer_change_sompi,
            miner_fee_sompi=plan.miner_fee_sompi,
            feerate=plan.feerate,
        )
