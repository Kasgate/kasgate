"""Shared fakes for the channel tests: an in-memory chain and a mocked gateway built on the gateway's OWN channel code
(`app.channels`: params model, script match, voucher decoding and `check_voucher`), so the SDK is checked against the
real verifier, not against a re-implementation."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import kaspa
from app.channels import (
    ChannelParamsOut,
    ChannelSnapshot,
    VoucherRejected,
    check_voucher,
    decode_voucher_header,
    expected_script_public_key,
)
from app.channels.covenant import (
    LEGACY_SOURCE_SHA256,
    detect_channel_close_fee_bps,
    p2sh_script_public_key,
    redeem_script,
)
from app.channels.errors import ChannelError
from app.channels.voucher import CLOSE_FEE_BPS, LEGACY_CLOSE_FEE_BPS
from conftest import MERCHANT_KEY, OTHER_KEY, PAYER_KEY, TREASURY

from kasgate_client.channel_protocol import xonly_pubkey_hex


def _load_open_vector_module() -> Any:
    """The pure-Python BIP-340 reference + open-message builder of the shared vector generator (independent of the SDK)."""
    path = Path(__file__).with_name("vectors") / "gen_channel_open_v1.py"
    spec = importlib.util.spec_from_file_location("gen_channel_open_v1", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["gen_channel_open_v1"] = module
    spec.loader.exec_module(module)
    return module


OPEN_REF = _load_open_vector_module()

BUYER_KEY = PAYER_KEY
BUYER_PUB = xonly_pubkey_hex(kaspa.PrivateKey(BUYER_KEY))
MERCHANT_PUB = xonly_pubkey_hex(kaspa.PrivateKey(MERCHANT_KEY))
OTHER_PUB = xonly_pubkey_hex(kaspa.PrivateKey(OTHER_KEY))
BUYER_ADDRESS = (
    kaspa.PrivateKey(BUYER_KEY).to_public_key().to_address("testnet").to_string()
)
PRIVATE_CHANNEL_PUB = OTHER_PUB  # stands in for a per-channel derived x-only key; differs from MERCHANT_PUB
PRICE = 60_000_000
SLUG = "demo"
CAPACITY = 500_000_000
API_KEY = "kg_" + "a" * 40


def gateway_params(price: int = PRICE) -> ChannelParamsOut:
    return ChannelParamsOut(
        merchant_pubkey=MERCHANT_PUB, treasury_address=TREASURY, price_sompi=price
    )


def entry(
    txid: str,
    index: int,
    amount: int,
    address: str,
    spk: Any,
    *,
    covenant: str | None = None,
    daa: int = 1000,
):
    return {
        "address": address,
        "outpoint": {"transactionId": txid, "index": index},
        "utxoEntry": {
            "amount": amount,
            "scriptPublicKey": {"version": int(spk.version), "script": str(spk.script)},
            "blockDaaScore": daa,
            "isCoinbase": False,
            "covenantId": covenant,
        },
    }


class FakeChain:
    """Minimal node: UTXOs by address, a DAA clock, and `submit` that records the tx and creates its outputs."""

    def __init__(self) -> None:
        self.utxo_sets: dict[str, list[dict[str, Any]]] = {}
        self.daa = 2000
        self.rate = 1
        self.submitted: list[Any] = []
        self.fail_submit = False

    def add(self, address: str, item: dict[str, Any]) -> None:
        self.utxo_sets.setdefault(address, []).append(item)

    def fund_wallet(self, amount: int = 1_000_00000000) -> None:
        spk = kaspa.pay_to_address_script(kaspa.Address(BUYER_ADDRESS))
        self.add(BUYER_ADDRESS, entry("aa" * 32, 0, amount, BUYER_ADDRESS, spk))

    async def utxos(self, address: str) -> list[dict[str, Any]]:
        return [dict(e) for e in self.utxo_sets.get(address, [])]

    async def feerate(self) -> int:
        return self.rate

    async def virtual_daa_score(self) -> int:
        return self.daa

    async def submit(self, tx: Any) -> str:
        if self.fail_submit:
            raise RuntimeError("node refused")
        self.submitted.append(tx)
        data = tx.to_dict()
        # like the node: the id is recomputed from the transaction as submitted (covenant bindings included)
        node_id = str(kaspa.Transaction.from_dict(data).finalize())
        for index, out in enumerate(data["outputs"]):
            spk = kaspa.ScriptPublicKey(
                out["scriptPublicKey"]["version"], out["scriptPublicKey"]["script"]
            )
            address = kaspa.address_from_script_public_key(spk, "testnet").to_string()
            covenant = (out.get("covenant") or {}).get("covenantId")
            self.add(
                address,
                entry(
                    node_id,
                    index,
                    out["value"],
                    address,
                    spk,
                    covenant=covenant,
                    daa=self.daa,
                ),
            )
        return node_id

    async def aclose(self) -> None:
        return None


class FakeGateway:
    """Mocked KasGate gateway: params, open, voucher-paid proxy and the merchant `latest` API."""

    def __init__(
        self, chain: FakeChain, price: int = PRICE, *, private: bool = False
    ) -> None:
        self.chain = chain
        self.params = gateway_params(price)
        # Private 402 endpoint (kasgate-private-402-v1): GET /v1/channels/params hands out a per-channel derived key
        # (not the endpoint's static MERCHANT_PUB) and POST /v1/channels REQUIRES that key as merchant_pubkey.
        self.private = private
        if private:
            self.params = ChannelParamsOut(
                merchant_pubkey=PRIVATE_CHANNEL_PUB,
                treasury_address=TREASURY,
                price_sompi=price,
            )
        self.channels: dict[str, dict[str, Any]] = {}
        self.lock = asyncio.Lock()
        self.requests: list[httpx.Request] = []
        self.committed: list[tuple[int, int]] = []
        self.drop_response_once = (
            False  # commit the voucher, then lose the response (client sees a timeout)
        )
        self.drop_request_once = False  # lose the request before the gateway sees it
        self.force_reject: tuple[int, dict[str, Any]] | None = None
        self.params_override: dict[str, Any] | None = None
        # True = behave like a gateway from before the 1.0 % covenant: serve and accept the 1.5 % covenant, so a test can
        # create a legacy channel and then flip this off (the gateway upgrade) to check it still pays and closes.
        self.legacy_150bps_opens = False
        self.params_drop: set[str] = set()  # fields removed from the served params
        self.channel_id_override: str | None = None
        self.status = "open"
        self.api_key = API_KEY
        self.channel_tweak: dict[
            str, Any
        ] = {}  # fields to overwrite/remove (None removes) in the served channel
        self.voucher_tweak: dict[
            str, Any
        ] = {}  # fields to overwrite in the served voucher (inconsistency tests)
        self.open_bodies: list[dict[str, Any]] = []  # every POST /v1/channels body
        self.open_tweak: dict[
            str, Any
        ] = {}  # fields to overwrite/remove (None removes) in the 201 and 409 channel_exists answers

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self.handle), timeout=5.0
        )

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/v1/channels/params":
            body = self.params.model_dump(mode="json")
            if self.legacy_150bps_opens:
                body["source_sha256"] = LEGACY_SOURCE_SHA256
            body.update(self.params_override or {})
            for name in self.params_drop:
                body.pop(name, None)
            body["unknown_future_field"] = {"x": 1}
            return httpx.Response(200, json=body)
        if path == "/v1/channels" and request.method == "POST":
            return await self._open(request)
        if path.startswith("/v1/merchant/channels/") and path.endswith("/latest"):
            return self._latest(request, path.split("/")[4])
        if path.startswith("/v1/proxy/"):
            return await self._paid(request)
        return httpx.Response(404, json={"error": "not_found", "message": path})

    async def _open(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.open_bodies.append(body)
        assert set(body) - {"merchant_pubkey"} == {
            "slug",
            "funding_txid",
            "output_index",
            "buyer_pubkey",
            "capacity_sompi",
            "buyer_sig",
            "expected_price_sompi",
        }
        # the gateway side (mirrors main's open_channel): a private endpoint requires the issued per-channel key; an
        # ordinary one takes merchant_pubkey only when it equals the endpoint's static key
        if self.private and "merchant_pubkey" not in body:
            return httpx.Response(
                422, json={"error": "private_channel_key_unknown", "message": "send it"}
            )
        if (
            "merchant_pubkey" in body
            and body["merchant_pubkey"] != self.params.merchant_pubkey
        ):
            return httpx.Response(
                422,
                json={"error": "merchant_pubkey_mismatch", "message": "not this key"},
            )
        # verify buyer_sig over merchant_pubkey EXACTLY as sent, then the expected price
        digest = OPEN_REF.open_digest(OPEN_REF.open_message(body))
        if not OPEN_REF.schnorr_verify(
            digest,
            bytes.fromhex(body["buyer_pubkey"]),
            bytes.fromhex(body["buyer_sig"]),
        ):
            return httpx.Response(
                422, json={"error": "bad_signature", "message": "buyer_sig"}
            )
        if body["expected_price_sompi"] != self.params.price_sompi:
            return httpx.Response(
                422, json={"error": "price_mismatch", "message": "price changed"}
            )
        buyer = bytes.fromhex(body["buyer_pubkey"])
        spk = expected_script_public_key(self.params, buyer).hex()
        if self.legacy_150bps_opens:
            spk = p2sh_script_public_key(
                redeem_script(
                    buyer,
                    bytes.fromhex(self.params.merchant_pubkey),
                    self.params.treasury_address,
                    self.params.timeout_daa,
                    2,
                    LEGACY_CLOSE_FEE_BPS,
                )
            ).hex()
        for items in self.chain.utxo_sets.values():
            for item in items:
                if item["outpoint"] == {
                    "transactionId": body["funding_txid"],
                    "index": body["output_index"],
                }:
                    version = item["utxoEntry"]["scriptPublicKey"]
                    got = (
                        int(version["version"]).to_bytes(2, "big").hex()
                        + version["script"]
                    )
                    if got != spk:
                        return httpx.Response(
                            422, json={"error": "script_mismatch", "message": "script"}
                        )
                    if item["utxoEntry"]["amount"] != body["capacity_sompi"]:
                        return httpx.Response(
                            422, json={"error": "amount_mismatch", "message": "amount"}
                        )
                    covenant = item["utxoEntry"]["covenantId"]
                    if covenant in self.channels:
                        return httpx.Response(
                            409,
                            json=self._tweaked(
                                {
                                    "error": "channel_exists",
                                    "message": "already registered",
                                    "slug": self.channels[covenant]["slug"],
                                    "price_sompi": self.channels[covenant][
                                        "price_sompi"
                                    ],
                                }
                            ),
                        )
                    self.channels[covenant] = {
                        "covenant_id": covenant,
                        "slug": body["slug"],
                        "buyer_pubkey": body["buyer_pubkey"],
                        "capacity_sompi": body["capacity_sompi"],
                        "funding_tx_id": body["funding_txid"],
                        "output_index": body["output_index"],
                        "open_daa": item["utxoEntry"]["blockDaaScore"],
                        "timeout_daa": self.params.timeout_daa,
                        "last_sequence": 0,
                        "last_settled_sompi": 0,
                        "last_voucher_sig": None,
                        "merchant_pubkey": self.params.merchant_pubkey,
                        "script_public_key": spk,
                        "price_sompi": self.params.price_sompi,
                    }
                    return httpx.Response(
                        201,
                        json=self._tweaked(
                            {
                                "channel_id": self.channel_id_override or covenant,
                                "slug": body["slug"],
                                "price_sompi": self.params.price_sompi,
                            }
                        ),
                    )
        return httpx.Response(
            409, json={"error": "not_found_retry", "message": "not yet"}
        )

    def _tweaked(self, answer: dict[str, Any]) -> dict[str, Any]:
        for key, value in self.open_tweak.items():
            if value is None:
                answer.pop(key, None)
            else:
                answer[key] = value
        return answer

    def _snapshot(self, ch: dict[str, Any]) -> ChannelSnapshot:
        return ChannelSnapshot(
            covenant_id=ch["covenant_id"],
            buyer_pubkey=ch["buyer_pubkey"],
            capacity_sompi=ch["capacity_sompi"],
            open_daa=ch["open_daa"],
            timeout_daa=ch["timeout_daa"],
            last_sequence=ch["last_sequence"],
            last_settled_sompi=ch["last_settled_sompi"],
            status=self.status,
            close_fee_bps=self.close_fee_bps(ch),
        )

    def close_fee_bps(self, ch: dict[str, Any]) -> int:
        """The gateway's zero-migration rule: the rate of whichever pinned covenant reproduces the recorded script."""
        bps = detect_channel_close_fee_bps(
            ch["script_public_key"],
            bytes.fromhex(ch["buyer_pubkey"]),
            bytes.fromhex(ch["merchant_pubkey"]),
            self.params.treasury_address,
            ch["timeout_daa"],
        )
        return CLOSE_FEE_BPS if bps is None else bps

    @staticmethod
    def _reject(reason: str, message: str = "") -> httpx.Response:
        return httpx.Response(
            402,
            json={
                "error": "channel_payment_rejected",
                "reason": reason,
                "message": message or reason,
            },
        )

    async def _paid(self, request: httpx.Request) -> httpx.Response:
        if self.drop_request_once:
            self.drop_request_once = False
            raise httpx.ReadTimeout("lost before the gateway", request=request)
        if self.force_reject is not None:
            status, body = self.force_reject
            return httpx.Response(status, json=body)
        header = request.headers.get("X-KasGate-Channel-Voucher")
        if header is None:
            return httpx.Response(
                402, json={"error": "payment_required", "message": "pay"}
            )
        try:
            voucher = decode_voucher_header(header)
        except ChannelError as exc:
            return self._reject(exc.code, exc.detail)
        async with self.lock:  # models the gateway's SELECT ... FOR UPDATE
            ch = self.channels.get(voucher.covenant_id)
            if ch is None:
                return self._reject("channel_not_found")
            await asyncio.sleep(0)
            try:
                accepted = check_voucher(
                    self._snapshot(ch), voucher, self.params.price_sompi, self.chain.daa
                )
            except VoucherRejected as exc:
                return self._reject(exc.code, exc.detail)
            ch.update(
                last_sequence=accepted.sequence,
                last_settled_sompi=accepted.settled_sompi,
                last_voucher_sig=accepted.sig,
            )
            self.committed.append((accepted.sequence, accepted.settled_sompi))
        if self.drop_response_once:
            self.drop_response_once = False
            raise httpx.ReadTimeout(
                "response lost after the gateway committed", request=request
            )
        return httpx.Response(200, json={"ok": True, "sequence": accepted.sequence})

    def _latest(self, request: httpx.Request, channel_id: str) -> httpx.Response:
        if request.headers.get("Authorization") != f"Bearer {self.api_key}":
            return httpx.Response(401, json={"detail": "invalid API key"})
        ch = self.channels.get(channel_id)
        if ch is None:
            return httpx.Response(
                404, json={"error": "channel_not_found", "message": "no"}
            )
        settled = ch["last_settled_sompi"]
        from app.channels import closable, close_fee

        channel = {
            "channel_id": channel_id,
            "covenant_id": channel_id,
            "slug": ch["slug"],
            "status": self.status,
            "buyer_pubkey": ch["buyer_pubkey"],
            "capacity_sompi": ch["capacity_sompi"],
            "price_sompi": self.params.price_sompi,
            "funding_tx_id": ch["funding_tx_id"],
            "output_index": ch["output_index"],
            "last_sequence": ch["last_sequence"],
            "last_settled_sompi": settled,
            "close_fee_sompi": close_fee(settled, self.close_fee_bps(ch)),
            "close_fee_bps": self.close_fee_bps(ch),
            "closable": closable(settled, self.close_fee_bps(ch)),
            "open_daa": ch["open_daa"],
            "timeout_daa": ch["timeout_daa"],
            "close_by_daa": ch["open_daa"] + ch["timeout_daa"] - 36000,
            "refund_after_daa": ch["open_daa"] + ch["timeout_daa"],
            "close_by_approx_at": None,
            "close_tx_id": None,
            "created_at": "2026-12-03T00:00:00Z",
            "updated_at": "2026-12-03T00:00:00Z",
            "merchant_pubkey": ch["merchant_pubkey"],
            "script_public_key": ch["script_public_key"],
            "brand_new_field": 1,
        }
        for key, value in self.channel_tweak.items():
            if value is None:
                channel.pop(key, None)
            else:
                channel[key] = value
        voucher = None
        if ch["last_sequence"] > 0:
            voucher = {
                "covenant_id": channel_id,
                "sequence": ch["last_sequence"],
                "settled_sompi": settled,
                "sig": ch["last_voucher_sig"],
                **self.voucher_tweak,
            }
        return httpx.Response(200, json={"channel": channel, "voucher": voucher})
