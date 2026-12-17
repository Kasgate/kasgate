"""Buyer side of kasgate-channels-v1 (testnet-10; mainnet behind `allow_mainnet=True`): open a covenant channel, pay with vouchers, refund after timeout.

Voucher safety rules (the gateway accepts exactly `sequence == last + 1` and `settled == last_settled + price`):

* one asyncio lock per channel; a voucher is signed, PERSISTED (fsync) and only then sent;
* a higher sequence is never signed while an earlier voucher is unacknowledged. If an attempt ends without an
  answer (timeout, connection loss) the voucher is kept as `pending` and RESENT on the next call; the gateway answering
  `bad_sequence` to a resend proves it had committed it, so the SDK advances instead of paying twice;
* capacity (`settled + fee + 0.2 KAS + max_miner_fee <= capacity`) and `max_spend_per_call_kas` are enforced before
  signing, so the SDK never signs a voucher the gateway would have to reject or a buyer would regret.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

import httpx
from pydantic import ValidationError
from typing_extensions import Self

from .channel_chain import (
    ChannelChain,
    KaspaRpcChain,
    RefundPlan,
    build_funding_tx,
    build_refund_tx,
    entry_amount,
    entry_covenant_id,
    entry_daa,
    entry_outpoint,
    find_entry,
    wait_for_entry,
)
from .channel_protocol import (
    ADDRESS_NETWORK_TYPES,
    CHANNEL_REJECTED,
    HEADER_CHANNEL_VOUCHER,
    SAFETY_MARGIN_DAA,
    SLUG_RE,
    ZERO_COVENANT_ID,
    ChannelOpenRequest,
    ChannelOpenResponse,
    ChannelParams,
    Voucher,
    channel_address,
    close_fee_bps_of,
    encode_voucher_header,
    expected_script_public_key,
    fits_capacity,
    network_byte,
    parse_private_key_hex,
    redeem_script,
    resolve_network,
    sign_digest_bip340,
    spk_hex_of_entry,
    verify_params,
    voucher_digest,
    xonly_pubkey_hex,
)
from .channel_state import ChannelRecord, ChannelStateStore, PendingVoucher
from .constants import (
    DEFAULT_MAX_NETWORK_FEE_SOMPI,
    DEFAULT_MAX_PRICE_SOMPI,
    HEADER_PAYMENT_SIGNATURE,
    HEADER_RECEIPT,
    RECEIPTS_PATH,
    SOMPI_PER_KAS,
)
from .exceptions import (
    ChannelCapacityError,
    ChannelExpiringError,
    ChannelNetworkError,
    ChannelProtocolError,
    ChannelRefundNotAvailableError,
    ChannelStateError,
    ChannelTransactionError,
    ChannelVoucherRejectedError,
    ConfigurationError,
    ReceiptInvalid,
    ReceiptMissing,
    error_details,
)
from .receipt import (
    ChannelDeliveryReceipt,
    DeliveryReceipt,
    normalize_request_target,
    parse_delivery_receipt,
    parse_x_kasgate_receipt_header,
    pick_header_or_trailer_receipt,
    verify_receipt,
)

PARAMS_PATH: Final = "/v1/channels/params"
CHANNELS_PATH: Final = "/v1/channels"
DEFAULT_HTTP_TIMEOUT: Final = 60.0
OPEN_RETRIES: Final = 4
OPEN_RETRY_SECONDS: Final = 3.0
_NOT_COMMITTED_503: Final = "rpc_unavailable"


def kas_to_sompi(kas: float | str | Decimal) -> int:
    value = (Decimal(str(kas)) * SOMPI_PER_KAS).to_integral_value()
    return int(value)


class ChannelBuyer:
    """Opens channels and pays through them. One instance per (key, state directory)."""

    def __init__(
        self,
        private_key_hex: str,
        gateway_url: str,
        *,
        network: str = "testnet-10",
        allow_mainnet: bool = False,
        max_spend_per_call_kas: float | str | Decimal = Decimal(DEFAULT_MAX_PRICE_SOMPI)
        / SOMPI_PER_KAS,
        max_network_fee_sompi: int = DEFAULT_MAX_NETWORK_FEE_SOMPI,
        state_dir: str | Path | None = None,
        rpc_url: str | None = None,
        chain: ChannelChain | None = None,
        http_client: httpx.AsyncClient | None = None,
        http_timeout: float = DEFAULT_HTTP_TIMEOUT,
        verify_receipt: bool = False,
        receipt_signing_pubkey: str | None = None,
        receipt_signing_pubkeys: list[Any] | None = None,
    ) -> None:
        self.network = resolve_network(network, allow_mainnet=allow_mainnet)
        # Only reachable for mainnet after the explicit opt-in above.
        self._allow_mainnet = self.network == "mainnet"
        self._key = parse_private_key_hex(private_key_hex)
        self.buyer_pubkey = xonly_pubkey_hex(self._key)
        self.address = str(
            self._key.to_public_key()
            .to_address(ADDRESS_NETWORK_TYPES[self.network])
            .to_string()
        )
        self.max_spend_per_call_sompi = kas_to_sompi(max_spend_per_call_kas)
        if self.max_spend_per_call_sompi <= 0:
            raise ConfigurationError("max_spend_per_call_kas must be positive")
        self.max_network_fee_sompi = max_network_fee_sompi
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
        self._store = ChannelStateStore(state_dir)
        self._store.lock()
        self._locks: dict[str, asyncio.Lock] = {}
        self.last_refund: RefundPlan | None = (
            None  # the most recent refund transaction plan (fee, feerate)
        )
        self.verify_receipt = bool(verify_receipt)
        self.receipt_signing_pubkey = receipt_signing_pubkey
        self.receipt_signing_pubkeys = receipt_signing_pubkeys
        if (
            self.verify_receipt
            and not self.receipt_signing_pubkey
            and not self.receipt_signing_pubkeys
        ):
            raise ConfigurationError(
                "verify_receipt=True requires receipt_signing_pubkey or receipt_signing_pubkeys"
            )

    async def aclose(self) -> None:
        if self._own_http:
            await self._http.aclose()
        if self._own_chain:
            await self._chain.aclose()
        self._store.unlock()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ------------------------------------------------------------------------------------- open

    async def fetch_params(self, slug: str) -> ChannelParams:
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
                f"malformed channel params from the gateway: {exc.error_count()} errors"
            ) from exc
        verify_params(params, network=self.network, allow_mainnet=self._allow_mainnet)
        return params

    async def open(self, slug: str, capacity_sompi: int) -> ChannelRecord:
        """Fetch + verify params, compile locally, fund the covenant from the buyer wallet, register with the gateway.

        Returns the persisted record (`covenant_id` is the channel id). Spends `capacity_sompi` plus the network fee."""
        if not isinstance(slug, str) or SLUG_RE.fullmatch(slug) is None:
            # checked before anything is funded: the registration signature covers the slug
            raise ConfigurationError(
                "slug must match ^[a-z0-9](?:[a-z0-9-]{1,62}[a-z0-9])$"
            )
        params = await self.fetch_params(slug)
        if params.price_sompi > self.max_spend_per_call_sompi:
            raise ChannelCapacityError(
                f"price {params.price_sompi} sompi exceeds max_spend_per_call_kas "
                f"({self.max_spend_per_call_sompi} sompi); not opening a channel"
            )
        if isinstance(capacity_sompi, bool) or not isinstance(capacity_sompi, int):
            raise ConfigurationError("capacity_sompi must be an integer")
        if capacity_sompi < params.min_capacity_sompi:
            raise ConfigurationError(
                f"capacity_sompi must be at least {params.min_capacity_sompi}"
            )
        if not fits_capacity(
            params.price_sompi, capacity_sompi, close_fee_bps_of(params)
        ):
            raise ConfigurationError(
                "capacity is too small for even one call at this price"
            )

        mainnet = self._allow_mainnet
        redeem = redeem_script(params, self.buyer_pubkey, allow_mainnet=mainnet)
        expected_spk = expected_script_public_key(
            params, self.buyer_pubkey, allow_mainnet=mainnet
        ).hex()
        address = channel_address(params, self.buyer_pubkey, allow_mainnet=mainnet)
        entries = await self._chain.utxos(self.address)
        plan = build_funding_tx(
            entries,
            self._key,
            self.address,
            redeem,
            capacity_sompi,
            await self._chain.feerate(),
            max_network_fee_sompi=self.max_network_fee_sompi,
        )
        genesis = plan.tx.to_dict()["outputs"][plan.output_index].get("covenant")
        if (
            not genesis
            or not genesis.get("covenantId")
            or str(genesis["covenantId"]).lower() == ZERO_COVENANT_ID.hex()
        ):
            raise ChannelTransactionError(
                "funding transaction carries no (or an all-zero) covenant binding"
            )
        covenant_id = str(genesis["covenantId"]).lower()
        record = ChannelRecord(
            status="funded",
            slug=slug,
            covenant_id=covenant_id,
            buyer_pubkey=self.buyer_pubkey,
            funding_txid=plan.tx_id,
            output_index=plan.output_index,
            capacity_sompi=capacity_sompi,
            price_sompi=params.price_sompi,
            open_daa=0,
            params=params,
        )
        self._store.save(
            record
        )  # write-ahead: the funds are recoverable (refund) even if we crash now
        txid = await self._chain.submit(plan.tx)
        if txid != plan.tx_id:
            # The node accepted the transaction, so the funds ARE in the covenant: keep the node's id (the real
            # outpoint) in the state so refund/register can find it, and say how to finish the open.
            self._store.save(record.model_copy(update={"funding_txid": txid}))
            raise ChannelTransactionError(
                f"node returned transaction id {txid} but the SDK signed {plan.tx_id}; the node's id is "
                f"recorded and the funded channel {covenant_id} is NOT registered with the gateway. Recover with "
                f"`kasgate-channel register --channel-id {covenant_id} --network {self.network}` or "
                f"ChannelBuyer.register(channel_id); it can also be refunded after the timeout"
            )

        entry = await wait_for_entry(self._chain, address, txid, plan.output_index)
        if spk_hex_of_entry(entry["utxoEntry"]["scriptPublicKey"]) != expected_spk:
            raise ChannelProtocolError(
                "funded output script_public_key differs from the locally compiled channel"
            )
        if (
            entry_amount(entry) != capacity_sompi
            or entry_covenant_id(entry) != covenant_id
        ):
            raise ChannelProtocolError(
                "funded output amount or covenant id differs from the funding transaction"
            )
        record = record.model_copy(update={"open_daa": entry_daa(entry)})
        self._store.save(record)

        channel_id = await self._register(record)
        if channel_id != covenant_id:
            raise ChannelProtocolError(
                "gateway channel_id differs from the covenant id of the funded output"
            )
        record = record.model_copy(update={"status": "open"})
        self._store.save(record)
        return record

    async def register(
        self, channel_id: str, funding_txid: str | None = None
    ) -> ChannelRecord:
        """Recover a funded-but-unregistered channel: find its covenant UTXO on-chain (by covenant id; `funding_txid`
        is optional extra confirmation), repair the local outpoint/open DAA, then register it with the gateway.
        Broadcasts nothing."""
        async with self._lock_for(channel_id):
            record = self._load(channel_id)
            if record.status in ("closed", "refunded"):
                raise ChannelStateError(
                    f"channel {channel_id} is already {record.status}"
                )
            address = channel_address(
                record.params, record.buyer_pubkey, allow_mainnet=self._allow_mainnet
            )
            matches = [
                e
                for e in await self._chain.utxos(address)
                if entry_covenant_id(e) == channel_id
            ]
            if funding_txid is not None:
                matches = [
                    e for e in matches if entry_outpoint(e)[0] == funding_txid.lower()
                ]
            if len(matches) != 1:
                raise ChannelStateError(
                    f"expected exactly one UTXO of covenant {channel_id} at {address}, found {len(matches)}"
                )
            entry = matches[0]
            if (
                spk_hex_of_entry(entry["utxoEntry"]["scriptPublicKey"])
                != expected_script_public_key(
                    record.params, record.buyer_pubkey, allow_mainnet=self._allow_mainnet
                ).hex()
            ):
                raise ChannelProtocolError(
                    "on-chain channel output script differs from the locally compiled channel"
                )
            if entry_amount(entry) != record.capacity_sompi:
                raise ChannelProtocolError(
                    "on-chain channel amount differs from the local record"
                )
            txid, index = entry_outpoint(entry)
            record = record.model_copy(
                update={
                    "funding_txid": txid,
                    "output_index": index,
                    "open_daa": entry_daa(entry),
                }
            )
            self._store.save(record)
            if await self._register(record) != channel_id:
                raise ChannelProtocolError(
                    "gateway channel_id differs from the covenant id of the funded output"
                )
            record = record.model_copy(update={"status": "open"})
            self._store.save(record)
            return record

    async def _register(self, record: ChannelRecord) -> str:
        """POST /v1/channels with a buyer-signed open request; returns the gateway's channel id.

        The request carries `buyer_sig` (over exactly the fields it sends), `expected_price_sompi` (the price the
        SDK saw in GET /v1/channels/params, i.e. `record.price_sompi`) and `merchant_pubkey`: the key of the channel
        params this channel was compiled and funded with (`record.params`, the snapshot taken at `open`, so
        `register` recovery sends the same key). `GET /v1/channels/params` returns that field on every endpoint:
        a fresh per-channel key on a Private 402 endpoint (where `POST /v1/channels` requires it) and the
        endpoint's static key otherwise (where the gateway accepts it only when it is that key). The signature
        covers it exactly as sent; a malformed value raises `ChannelProtocolError` before anything is signed or
        sent. The answer must echo the requested slug and
        that price, for a 201 and for a `409 channel_exists` alike; anything else raises before a voucher is signed,
        and the funded channel stays recorded locally (status `funded`) so it can be refunded after the timeout."""
        body = ChannelOpenRequest.signed(
            self._key,
            slug=record.slug,
            funding_txid=record.funding_txid,
            output_index=record.output_index,
            buyer_pubkey=record.buyer_pubkey,
            capacity_sompi=record.capacity_sompi,
            merchant_pubkey=record.params.merchant_pubkey,
            expected_price_sompi=record.price_sompi,
            network=record.params.network,
        ).to_json_body()
        for attempt in range(OPEN_RETRIES):
            response = await self._http.post(
                f"{self._gateway}{CHANNELS_PATH}", json=body
            )
            code, message = ("", "")
            if response.status_code != 201:
                code, message = error_details(response)
            if response.status_code == 201:
                try:
                    answer = ChannelOpenResponse.model_validate_json(response.content)
                except ValidationError as exc:
                    raise ChannelProtocolError(
                        "malformed POST /v1/channels answer"
                    ) from exc
                self._check_registration_echo(record, answer.slug, answer.price_sompi)
                return answer.channel_id
            if response.status_code == 409 and code == "channel_exists":
                # Idempotent success only for the SAME slug and price: the channel is recorded for exactly what the
                # buyer asked for. Anything else (another slug or price, or no such fields) is not success.
                slug_seen, price_seen = self._recorded_echo(response)
                self._check_registration_echo(record, slug_seen, price_seen)
                return record.covenant_id
            if (
                response.status_code == 409
                and code == "not_found_retry"
                and attempt + 1 < OPEN_RETRIES
            ):
                await asyncio.sleep(OPEN_RETRY_SECONDS)
                continue
            raise ChannelProtocolError(
                f"POST {CHANNELS_PATH} failed ({response.status_code} {code}): {message}; the funded channel "
                f"{record.covenant_id} is recorded locally and can be refunded after the timeout"
            )
        raise ChannelProtocolError(
            "POST /v1/channels did not complete"
        )  # pragma: no cover

    @staticmethod
    def _recorded_echo(response: httpx.Response) -> tuple[object, object]:
        """The recorded channel's (slug, price_sompi) from a `409 channel_exists` body, None when absent."""
        try:
            parsed: Any = response.json()
        except ValueError:
            return None, None
        if isinstance(parsed, dict) and isinstance(parsed.get("detail"), dict):
            parsed = parsed["detail"]
        if not isinstance(parsed, dict):
            return None, None
        return parsed.get("slug"), parsed.get("price_sompi")

    @staticmethod
    def _check_registration_echo(
        record: ChannelRecord, slug: object, price_sompi: object
    ) -> None:
        """The gateway's recorded slug and price must equal what this buyer asked for and saw in the params."""
        if slug is None or price_sompi is None:
            raise ChannelProtocolError(
                "the gateway did not report the registered channel's slug and price_sompi; refusing to send vouchers. "
                f"The funded channel {record.covenant_id} is recorded locally and can be refunded after the timeout"
            )
        if not isinstance(slug, str) or slug != record.slug:
            raise ChannelProtocolError(
                f"the gateway registered channel {record.covenant_id} under slug {slug!r}, not the requested "
                f"{record.slug!r}; refusing to send vouchers. The funded channel is recorded locally and can be "
                "refunded after the timeout"
            )
        if (
            isinstance(price_sompi, bool)
            or not isinstance(price_sompi, int)
            or price_sompi != record.price_sompi
        ):
            raise ChannelProtocolError(
                f"the gateway registered channel {record.covenant_id} at price_sompi {price_sompi!r}, but the "
                f"channel params said {record.price_sompi}; refusing to send vouchers. The funded channel is "
                "recorded locally and can be refunded after the timeout"
            )

    # ------------------------------------------------------------------------------------- pay

    def _load(self, channel_id: str) -> ChannelRecord:
        """The stored record, refused when it belongs to another network than this buyer's (no cross-network reuse)."""
        record = self._store.load(channel_id)
        if record.params.network != self.network:
            raise ChannelNetworkError(
                f"channel {channel_id} was opened on {record.params.network}; this buyer is configured for "
                f"{self.network}"
            )
        return record

    def _lock_for(self, covenant_id: str) -> asyncio.Lock:
        lock = self._locks.get(covenant_id)
        if lock is None:
            lock = self._locks[covenant_id] = asyncio.Lock()
        return lock

    async def _assert_not_expiring(self, record: ChannelRecord) -> None:
        """Refuse before signing (or resending) inside the last hour of the voucher window; state is untouched."""
        cutoff = record.open_daa + record.params.timeout_daa - SAFETY_MARGIN_DAA
        current = await self._chain.virtual_daa_score()
        if current >= cutoff:
            raise ChannelExpiringError(
                f"channel {record.covenant_id} is expiring: virtual DAA {current} >= voucher cutoff {cutoff} "
                f"(open_daa + timeout_daa - {SAFETY_MARGIN_DAA}); no voucher signed, refund after "
                f"{record.open_daa + record.params.timeout_daa}"
            )

    def _sign(self, record: ChannelRecord) -> PendingVoucher:
        sequence = record.last_sequence + 1
        settled = record.last_settled_sompi + record.price_sompi
        if record.price_sompi > self.max_spend_per_call_sompi:
            raise ChannelCapacityError(
                f"per-call price {record.price_sompi} sompi exceeds max_spend_per_call_kas "
                f"({self.max_spend_per_call_sompi} sompi)"
            )
        if not fits_capacity(
            settled, record.capacity_sompi, close_fee_bps_of(record.params)
        ):
            raise ChannelCapacityError(
                f"voucher {sequence} (settled {settled}) would exceed the channel capacity {record.capacity_sompi}"
            )
        digest = voucher_digest(
            bytes.fromhex(record.covenant_id),
            sequence,
            settled,
            network_byte(record.params.network),
        )
        sig = sign_digest_bip340(digest, self._key)
        return PendingVoucher(sequence=sequence, settled_sompi=settled, sig=sig.hex())

    async def call(
        self,
        channel_id: str,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send one request paid by the next voucher of `channel_id`. Returns whatever the gateway/upstream answered
        (the voucher is consumed for any answer except a gateway rejection); raises `ChannelVoucherRejectedError` for
        a rejection and `ChannelCapacityError` before signing when the channel or the per-call cap cannot cover it."""
        outgoing = dict(headers or {})
        lowered = {name.lower() for name in outgoing}
        if (
            HEADER_CHANNEL_VOUCHER.lower() in lowered
            or HEADER_PAYMENT_SIGNATURE.lower() in lowered
        ):
            raise ConfigurationError(
                "the channel voucher must be the only payment header of the request"
            )
        target = (
            url
            if url.startswith(("http://", "https://"))
            else f"{self._gateway}/{url.lstrip('/')}"
        )
        async with self._lock_for(channel_id):
            record = self._load(channel_id)
            if record.status not in ("open",):
                raise ChannelStateError(
                    f"channel {channel_id} is {record.status}, not open"
                )
            for _ in range(2):
                await self._assert_not_expiring(record)
                if record.pending is None:
                    record = record.model_copy(update={"pending": self._sign(record)})
                    self._store.save(
                        record
                    )  # persisted BEFORE the voucher leaves the process
                pending = record.pending
                assert pending is not None
                voucher = Voucher(
                    covenant_id=record.covenant_id,
                    sequence=pending.sequence,
                    settled_sompi=pending.settled_sompi,
                    sig=pending.sig,
                )
                outgoing[HEADER_CHANNEL_VOUCHER] = encode_voucher_header(voucher)
                try:
                    response = await self._http.request(
                        method, target, headers=outgoing, **kwargs
                    )
                except httpx.HTTPError:
                    # No answer: the gateway may or may not have committed it. Keep it, flagged, and resend later.
                    record = record.model_copy(
                        update={
                            "pending": pending.model_copy(update={"ambiguous": True})
                        }
                    )
                    self._store.save(record)
                    raise
                rejected = self._rejection(response)
                if rejected is None:
                    record = self._commit(record, pending)
                    await self._enforce_delivery_receipt(
                        response,
                        channel_id=record.covenant_id,
                        sequence=pending.sequence,
                        settled_sompi=pending.settled_sompi,
                    )
                    return response
                reason, message = rejected
                if reason == "bad_sequence" and pending.ambiguous:
                    # The earlier, unanswered attempt had been committed: advance, then pay this call with the next one.
                    record = self._commit(record, pending)
                    continue
                if reason == "bad_sequence":
                    raise ChannelStateError(
                        f"gateway reports a different sequence than the local state for channel {channel_id}: {message}"
                    )
                # Rejected before the gateway committed anything: drop the unsent voucher (never a higher sequence).
                record = record.model_copy(update={"pending": None})
                self._store.save(record)
                raise ChannelVoucherRejectedError(
                    response.status_code, reason, message, response
                )
            raise ChannelStateError(
                "channel state did not converge after a resend"
            )  # pragma: no cover

    def _delivery_pubkey(self) -> str | list[Any]:
        if self.receipt_signing_pubkeys:
            return self.receipt_signing_pubkeys
        if self.receipt_signing_pubkey:
            return self.receipt_signing_pubkey
        raise ConfigurationError(
            "verify_receipt=True requires receipt_signing_pubkey or receipt_signing_pubkeys"
        )

    def _receipt_from_response(
        self, response: httpx.Response
    ) -> DeliveryReceipt | ChannelDeliveryReceipt | None:
        trailers = response.extensions.get("http_trailers") or response.extensions.get(
            "trailers"
        )
        trailer_raw = None
        if isinstance(trailers, httpx.Headers):
            trailer_raw = trailers.get(HEADER_RECEIPT)
        elif isinstance(trailers, Mapping):
            trailer_raw = trailers.get(HEADER_RECEIPT) or trailers.get(
                HEADER_RECEIPT.lower()
            )
        header_raw = response.headers.get(HEADER_RECEIPT)
        return pick_header_or_trailer_receipt(
            parse_x_kasgate_receipt_header(header_raw),
            parse_x_kasgate_receipt_header(trailer_raw),
        )

    async def _lookup_channel_receipt(
        self, channel_id: str, sequence: int
    ) -> DeliveryReceipt | ChannelDeliveryReceipt | None:
        path = f"{RECEIPTS_PATH}/{quote(f'channel:{channel_id}:{sequence}', safe='')}"
        try:
            looked = await self._http.get(f"{self._gateway}{path}")
        except httpx.HTTPError as exc:
            raise ReceiptInvalid(f"receipt lookup failed: {exc}") from exc
        if looked.status_code == 404:
            return None
        if looked.status_code != 200:
            raise ReceiptInvalid(
                f"receipt lookup failed with HTTP {looked.status_code}"
            )
        try:
            return parse_delivery_receipt(looked.content)
        except ReceiptInvalid:
            raise
        except Exception as exc:
            raise ReceiptInvalid(
                f"receipt lookup body cannot be decoded: {exc}"
            ) from exc

    async def _enforce_delivery_receipt(
        self,
        response: httpx.Response,
        *,
        channel_id: str,
        sequence: int,
        settled_sompi: int,
    ) -> None:
        """When verify_receipt is set, require a valid channel-paid kasgate-receipt-v1."""
        if not self.verify_receipt:
            return
        receipt = self._receipt_from_response(response)
        if receipt is None:
            receipt = await self._lookup_channel_receipt(channel_id, sequence)
        if receipt is None:
            raise ReceiptMissing(
                f"kasgate-receipt is missing from the header, trailer, and "
                f"GET {RECEIPTS_PATH}/channel:<channel_id>:<sequence>"
            )
        sent = response.request
        verify_receipt(
            receipt,
            response.content,
            self._delivery_pubkey(),
            channel_id=channel_id,
            sequence=sequence,
            settled_sompi=settled_sompi,
            request_method=sent.method,
            request_target=normalize_request_target(
                sent.url.raw_path.decode("latin-1")
            ),
            request_body=sent.content or b"",
            network=f"kaspa:{self.network}",
        )

    @staticmethod
    def _rejection(response: httpx.Response) -> tuple[str, str] | None:
        """(reason, message) when the gateway did NOT commit the voucher, else None (committed)."""
        if response.status_code == 429:
            return "rate_limited", "gateway rate limit"
        if response.status_code not in (402, 503):
            return None
        try:
            body: Any = response.json()
        except ValueError:
            return None
        if not isinstance(body, dict):
            return None
        if response.status_code == 402 and body.get("error") == CHANNEL_REJECTED:
            return str(body.get("reason", "unknown")), str(body.get("message", ""))[
                :500
            ]
        if response.status_code == 503 and body.get("error") == _NOT_COMMITTED_503:
            return _NOT_COMMITTED_503, str(body.get("message", ""))[:500]
        return None

    def _commit(self, record: ChannelRecord, pending: PendingVoucher) -> ChannelRecord:
        updated = record.model_copy(
            update={
                "last_sequence": pending.sequence,
                "last_settled_sompi": pending.settled_sompi,
                "pending": None,
            }
        )
        self._store.save(updated)
        return updated

    def state(self, channel_id: str) -> ChannelRecord:
        return self._load(channel_id)

    # ------------------------------------------------------------------------------------- refund

    async def refund(self, channel_id: str) -> str:
        """Refund the channel to the buyer wallet once its UTXO is `timeout_daa` old; returns the refund txid."""
        async with self._lock_for(channel_id):
            record = self._load(channel_id)
            if record.status in ("closed", "refunded"):
                raise ChannelStateError(
                    f"channel {channel_id} is already {record.status}"
                )
            address = channel_address(
                record.params, record.buyer_pubkey, allow_mainnet=self._allow_mainnet
            )
            utxos = await self._chain.utxos(address)
            entry = find_entry(utxos, record.funding_txid, record.output_index)
            if entry is None:
                # records written before the funding-txid fix hold the SDK's stale id: find the covenant UTXO
                # by its covenant id instead, and repair the outpoint
                by_covenant = [
                    e for e in utxos if entry_covenant_id(e) == record.covenant_id
                ]
                if len(by_covenant) != 1:
                    raise ChannelStateError(
                        f"channel UTXO {record.funding_txid}:{record.output_index} not found at {address}"
                    )
                entry = by_covenant[0]
                if (
                    spk_hex_of_entry(entry["utxoEntry"]["scriptPublicKey"])
                    != expected_script_public_key(
                        record.params,
                        record.buyer_pubkey,
                        allow_mainnet=self._allow_mainnet,
                    ).hex()
                ):
                    raise ChannelProtocolError(
                        "on-chain channel output script differs from the locally compiled channel"
                    )
                if entry_amount(entry) != record.capacity_sompi:
                    raise ChannelProtocolError(
                        "on-chain channel amount differs from the local record"
                    )
                txid_found, index_found = entry_outpoint(entry)
                record = record.model_copy(
                    update={"funding_txid": txid_found, "output_index": index_found}
                )
                self._store.save(record)
            age = await self._chain.virtual_daa_score() - entry_daa(entry)
            if age < record.params.timeout_daa:
                raise ChannelRefundNotAvailableError(
                    f"channel UTXO is {age} DAA old; refund is possible from {record.params.timeout_daa}"
                )
            plan = build_refund_tx(
                entry,
                record.params,
                self._key,
                self.address,
                await self._chain.feerate(),
                max_network_fee_sompi=self.max_network_fee_sompi,
                allow_mainnet=self._allow_mainnet,
            )
            self.last_refund = plan
            txid = await self._chain.submit(plan.tx)
            self._store.save(
                record.model_copy(update={"status": "refunded", "pending": None})
            )
            return txid
