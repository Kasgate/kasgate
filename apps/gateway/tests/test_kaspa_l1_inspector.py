"""Offline tests for the read only Kaspa L1 inspector core (mocked node RPC and public REST replies)."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import kaspa_l1_inspector as l1
from app.kaspa_l1_inspector import (
    InvalidKaspaInputError,
    KaspaTxNotFoundError,
    KaspaUpstreamError,
    KaspaUtxoItem,
    UnsupportedNetworkError,
    decode_kaspa_tx,
    decode_kcc20_tx,
    diff_address_utxo_snapshot,
    fetch_address_utxos_for_watch,
    inspect_address_utxos,
)

TN10 = "kaspa:testnet-10"
MAINNET = "kaspa:mainnet"
TN10_ADDRESS = "kaspatest:qrpqnjlvvrpj4d57fhtufl3du7ptg08aqqhqnr3qj5k3wuylyuar7gl52mvdm"
MAINNET_ADDRESS = "kaspa:qypmlhndw5zfe4g2zt4wzfpumn3h6shcf0g6fhjcajnl78s4f7jwczsejhn4fjr"
FIXTURES = Path(__file__).parent / "fixtures" / "kusdt"
KUSDT = "a1d9fd1347128011ad0036b077949d63274d5d3b8ac8351776c30c945ef2c2fb"


def _txid(n: int) -> str:
    return f"{n:064x}"


def _entry(
    tx_id: str,
    index: int,
    amount: Any,
    block_daa: Any = 1000,
    *,
    coinbase: Any = False,
    script: Any = "0000" + "20" + "11" * 32 + "ac",
) -> dict[str, Any]:
    return {
        "address": TN10_ADDRESS,
        "outpoint": {"transactionId": tx_id, "index": index},
        "utxoEntry": {"amount": amount, "scriptPublicKey": script, "blockDaaScore": block_daa, "isCoinbase": coinbase},
    }


class FakeEngine:
    def __init__(
        self,
        entries: Any = None,
        *,
        virtual: Any = 1100,
        utxo_error: Exception | None = None,
        dag_error: Exception | None = None,
    ) -> None:
        self.entries = [] if entries is None else entries
        self.virtual = virtual
        self.utxo_error = utxo_error
        self.dag_error = dag_error
        self.calls: list[str] = []

    async def utxos_for_address(self, address: str) -> list[dict[str, Any]]:
        self.calls.append(address)
        if self.utxo_error is not None:
            raise self.utxo_error
        return self.entries

    async def block_dag_info(self) -> dict[str, Any]:
        if self.dag_error is not None:
            raise self.dag_error
        if isinstance(self.virtual, dict):
            return self.virtual
        return {"virtualDaaScore": self.virtual}


# ---------------------------------------------------------------------------------------------- inspect_address_utxos


async def test_inspect_summary_aggregates_and_orders() -> None:
    entries = [
        _entry(_txid(1), 0, 500_000_000, 1000),
        _entry(_txid(2), 1, 50_000, 1095),
        _entry(_txid(3), 0, 200_000_000, 1100),
        _entry(_txid(4), 2, 99_999, 900, coinbase=True),
    ]
    engine = FakeEngine(entries, virtual=1100)
    summary = await inspect_address_utxos(TN10_ADDRESS, engine=engine, network=TN10)
    assert engine.calls == [TN10_ADDRESS]
    assert summary.address == TN10_ADDRESS
    assert summary.network == TN10
    assert summary.virtual_daa_score == 1100
    assert summary.utxo_count == 4
    assert summary.returned_count == 4
    assert summary.total_sompi == 700_149_999
    # min_confirmations 0: depth 0 (block 1100) is unconfirmed, everything deeper is confirmed.
    assert summary.unconfirmed_sompi == 200_000_000
    assert summary.confirmed_sompi == 500_149_999
    assert summary.confirmed_sompi + summary.unconfirmed_sompi == summary.total_sompi
    assert summary.largest_utxo_sompi == 500_000_000
    assert summary.smallest_utxo_sompi == 50_000
    assert summary.dust_utxo_count == 2
    assert [u.tx_id for u in summary.utxos] == [_txid(3), _txid(2), _txid(1), _txid(4)]
    first = summary.utxos[0]
    assert first.confirmations_daa == 0
    assert first.script_version == 0
    assert first.script_public_key_hex == "20" + "11" * 32 + "ac"
    assert summary.utxos[3].is_coinbase is True
    assert summary.utxos[3].confirmations_daa == 200


async def test_inspect_min_confirmations_threshold_and_limit() -> None:
    entries = [_entry(_txid(i), 0, 1_000_000 * i, 1100 - i) for i in range(1, 6)]
    summary = await inspect_address_utxos(
        TN10_ADDRESS, engine=FakeEngine(entries), network=TN10, limit=2, min_confirmations=3
    )
    assert summary.utxo_count == 5
    assert summary.returned_count == 2
    assert len(summary.utxos) == 2
    # depths 1..5; depth >= 3 means i >= 3: 3M + 4M + 5M
    assert summary.confirmed_sompi == 12_000_000
    assert summary.unconfirmed_sompi == 3_000_000


async def test_inspect_block_daa_above_virtual_is_zero_confirmations() -> None:
    summary = await inspect_address_utxos(
        TN10_ADDRESS, engine=FakeEngine([_entry(_txid(1), 0, 10, 5000)], virtual="1100"), network=TN10
    )
    assert summary.utxos[0].confirmations_daa == 0
    assert summary.unconfirmed_sompi == 10


async def test_inspect_empty_address() -> None:
    summary = await inspect_address_utxos(MAINNET_ADDRESS, engine=FakeEngine([]), network=MAINNET)
    assert summary.utxo_count == 0
    assert summary.total_sompi == 0
    assert summary.largest_utxo_sompi == 0
    assert summary.smallest_utxo_sompi == 0
    assert summary.utxos == []


async def test_inspect_dedupes_identical_outpoints_and_rejects_conflicts() -> None:
    dup = _entry(_txid(1), 0, 700_000)
    summary = await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine([dup, copy.deepcopy(dup)]), network=TN10)
    assert summary.utxo_count == 1
    assert summary.total_sompi == 700_000
    with pytest.raises(KaspaUpstreamError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine([dup, _entry(_txid(1), 0, 800_000)]), network=TN10)


@pytest.mark.parametrize(
    "network",
    ["kaspa:testnet-11", "mainnet", "testnet-10", "", "KASPA:MAINNET", None, 1, True],
)
async def test_inspect_rejects_unsupported_network(network: Any) -> None:
    with pytest.raises(UnsupportedNetworkError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(), network=network)


@pytest.mark.parametrize(
    ("address", "network"),
    [
        (MAINNET_ADDRESS, TN10),
        (TN10_ADDRESS, MAINNET),
        (TN10_ADDRESS[:-1] + ("q" if TN10_ADDRESS[-1] != "q" else "p"), TN10),
        (TN10_ADDRESS.upper(), TN10),
        (" " + TN10_ADDRESS, TN10),
        ("kaspatest:", TN10),
        ("kaspatest:qqqq", TN10),
        ("", TN10),
        ("kaspatest:" + "q" * 500, TN10),
        (None, TN10),
        (123, TN10),
        (b"kaspatest:x", TN10),
        (["kaspatest:x"], TN10),
    ],
)
async def test_inspect_rejects_bad_address(address: Any, network: str) -> None:
    with pytest.raises(InvalidKaspaInputError):
        await inspect_address_utxos(address, engine=FakeEngine(), network=network)


@pytest.mark.parametrize("limit", [0, -1, 501, True, False, 1.0, "10", None])
async def test_inspect_rejects_bad_limit(limit: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(), network=TN10, limit=limit)


@pytest.mark.parametrize("min_conf", [-1, 100_001, True, False, 2.5, "3", None])
async def test_inspect_rejects_bad_min_confirmations(min_conf: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(), network=TN10, min_confirmations=min_conf)


async def test_inspect_accepts_boundary_limits() -> None:
    for limit in (1, 500):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(), network=TN10, limit=limit)
    for min_conf in (0, 100_000):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(), network=TN10, min_confirmations=min_conf)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda e: e["utxoEntry"].__setitem__("amount", True),
        lambda e: e["utxoEntry"].__setitem__("amount", -1),
        lambda e: e["utxoEntry"].__setitem__("blockDaaScore", True),
        lambda e: e["utxoEntry"].__setitem__("isCoinbase", 1),
        lambda e: e["utxoEntry"].__setitem__("scriptPublicKey", "zz"),
        lambda e: e["utxoEntry"].__setitem__("scriptPublicKey", "00"),
        lambda e: e["outpoint"].__setitem__("index", True),
        lambda e: e["outpoint"].__setitem__("transactionId", "abc"),
        lambda e: e.pop("utxoEntry"),
        lambda e: e.pop("outpoint"),
    ],
)
async def test_inspect_malformed_node_entries_fail_closed(mutate: Callable[[dict[str, Any]], Any]) -> None:
    entry = _entry(_txid(1), 0, 1000)
    mutate(entry)
    with pytest.raises(KaspaUpstreamError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine([entry]), network=TN10)


@pytest.mark.parametrize("entries", [{"not": "a list"}, None, "x", [None], ["x"]])
async def test_inspect_malformed_node_list_fails_closed(entries: Any) -> None:
    engine = FakeEngine([])
    engine.entries = entries
    with pytest.raises(KaspaUpstreamError):
        await inspect_address_utxos(TN10_ADDRESS, engine=engine, network=TN10)


@pytest.mark.parametrize("virtual", [True, -1, None, "abc", 1.5, {"virtualDaaScore": False}])
async def test_inspect_malformed_virtual_daa_fails_closed(virtual: Any) -> None:
    engine = FakeEngine([])
    engine.virtual = virtual if not isinstance(virtual, dict) else virtual
    if isinstance(virtual, dict):
        engine.block_dag_info = lambda: _async(virtual)  # type: ignore[method-assign]
    with pytest.raises(KaspaUpstreamError):
        await inspect_address_utxos(TN10_ADDRESS, engine=engine, network=TN10)


async def _async(value: Any) -> Any:
    return value


async def test_inspect_node_errors_map_to_upstream_error() -> None:
    with pytest.raises(KaspaUpstreamError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(utxo_error=RuntimeError("down")), network=TN10)
    with pytest.raises(KaspaUpstreamError):
        await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine(dag_error=RuntimeError("down")), network=TN10)


async def test_inspect_accepts_digit_string_amounts_and_dict_scripts() -> None:
    entry = _entry(_txid(1), 0, "12345", "1000", script={"version": 0, "script": "20" + "22" * 32 + "ac"})
    summary = await inspect_address_utxos(TN10_ADDRESS, engine=FakeEngine([entry]), network=TN10)
    assert summary.total_sompi == 12345
    assert summary.utxos[0].script_public_key_hex == "20" + "22" * 32 + "ac"


# ---------------------------------------------------------------------------------------------- REST helpers


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return data


Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _rest_handler(
    tx: Any,
    *,
    status: int = 200,
    block_daa: Any = "651694978",
    block_status: int = 200,
    seen: list[str] | None = None,
    raw_body: bytes | None = None,
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        if request.url.path.startswith("/blocks/"):
            if block_status != 200:
                return httpx.Response(block_status, json={"detail": "nope"})
            return httpx.Response(200, json={"header": {"daaScore": block_daa}, "verboseData": {}})
        if raw_body is not None:
            return httpx.Response(status, content=raw_body, headers={"content-type": "application/json"})
        return httpx.Response(status, json=tx)

    return handler


def _plain_tx(tx_id: str) -> dict[str, Any]:
    return {
        "transaction_id": tx_id,
        "subnetwork_id": "0000000000000000000000000000000000000000",
        "mass": "2036",
        "block_time": 1797504910575,
        "is_accepted": True,
        "accepting_block_hash": "de" * 32,
        "inputs": [
            {
                "index": 0,
                "previous_outpoint_hash": "aa" * 32,
                "previous_outpoint_index": "2",
                "previous_outpoint_address": TN10_ADDRESS,
                "previous_outpoint_amount": 300_000_000,
                "signature_script": "41" + "00" * 65,
            },
            {
                "index": 1,
                "previous_outpoint_hash": "bb" * 32,
                "previous_outpoint_index": "0",
                "previous_outpoint_address": TN10_ADDRESS,
                "previous_outpoint_amount": "200000000",
                "signature_script": "41" + "00" * 65,
            },
        ],
        "outputs": [
            {
                "index": 0,
                "amount": 450_000_000,
                "script_public_key": "20" + "33" * 32 + "ac",
                "script_public_key_address": TN10_ADDRESS,
                "script_public_key_type": "pubkey",
            },
            {
                "index": 1,
                "amount": 49_990_000,
                "script_public_key": "aa20" + "44" * 32 + "87",
                "script_public_key_address": TN10_ADDRESS,
                "script_public_key_type": "scripthash",
            },
        ],
    }


# ---------------------------------------------------------------------------------------------- decode_kaspa_tx


async def test_decode_kaspa_tx_happy_path_with_engine() -> None:
    txid = _txid(7)
    seen: list[str] = []
    async with _client(_rest_handler(_plain_tx(txid), seen=seen)) as client:
        decoded = await decode_kaspa_tx(txid, network=TN10, http_client=client, engine=FakeEngine(virtual=651694988))
    assert seen[0] == (
        f"https://api-tn10.kaspa.org/transactions/{txid}?inputs=true&outputs=true&resolve_previous_outpoints=light"
    )
    assert seen[1].startswith("https://api-tn10.kaspa.org/blocks/" + "de" * 32)
    assert decoded.tx_id == txid
    assert decoded.is_accepted is True
    assert decoded.block_daa_score == 651694978
    assert decoded.confirmations_daa == 10
    assert decoded.mass == 2036
    assert decoded.block_time_ms == 1797504910575
    assert decoded.subnetwork_id == "00" * 20
    assert [i.prev_index for i in decoded.inputs] == [2, 0]
    assert decoded.inputs[0].sequence is None
    assert [o.script_type for o in decoded.outputs] == ["pubkey", "scripthash"]
    assert decoded.total_input_sompi == 500_000_000
    assert decoded.total_output_sompi == 499_990_000
    assert decoded.fee_sompi == 10_000


async def test_decode_kaspa_tx_mainnet_uses_mainnet_api_and_no_engine() -> None:
    txid = _txid(8)
    seen: list[str] = []
    async with _client(_rest_handler(_plain_tx(txid), seen=seen)) as client:
        decoded = await decode_kaspa_tx(txid, network=MAINNET, http_client=client)
    assert seen[0].startswith("https://api.kaspa.org/transactions/")
    assert decoded.confirmations_daa is None
    assert decoded.block_daa_score == 651694978


async def test_decode_kaspa_tx_engine_failure_gives_none_confirmations() -> None:
    txid = _txid(9)
    async with _client(_rest_handler(_plain_tx(txid))) as client:
        decoded = await decode_kaspa_tx(
            txid, network=TN10, http_client=client, engine=FakeEngine(dag_error=RuntimeError("down"))
        )
        decoded2 = await decode_kaspa_tx(txid, network=TN10, http_client=client, engine=FakeEngine(virtual=True))
    assert decoded.confirmations_daa is None
    assert decoded2.confirmations_daa is None


async def test_decode_kaspa_tx_block_lookup_failure_gives_none_daa() -> None:
    txid = _txid(10)
    async with _client(_rest_handler(_plain_tx(txid), block_status=500)) as client:
        decoded = await decode_kaspa_tx(txid, network=TN10, http_client=client, engine=FakeEngine())
    assert decoded.block_daa_score is None
    assert decoded.confirmations_daa is None


async def test_decode_kaspa_tx_unresolved_input_amount_and_negative_fee() -> None:
    txid = _txid(11)
    tx = _plain_tx(txid)
    tx["inputs"][1]["previous_outpoint_amount"] = None
    async with _client(_rest_handler(tx)) as client:
        decoded = await decode_kaspa_tx(txid, network=TN10, http_client=client)
    assert decoded.total_input_sompi is None
    assert decoded.fee_sompi is None

    tx2 = _plain_tx(txid)
    tx2["inputs"][1]["previous_outpoint_amount"] = 1
    async with _client(_rest_handler(tx2)) as client:
        decoded = await decode_kaspa_tx(txid, network=TN10, http_client=client)
    assert decoded.total_input_sompi == 300_000_001
    assert decoded.fee_sompi is None


async def test_decode_kaspa_tx_coinbase_without_inputs_has_zero_total_input() -> None:
    txid = _txid(12)
    tx = _plain_tx(txid)
    tx["inputs"] = []
    async with _client(_rest_handler(tx)) as client:
        decoded = await decode_kaspa_tx(txid, network=TN10, http_client=client)
    assert decoded.total_input_sompi == 0
    assert decoded.fee_sompi is None


@pytest.mark.parametrize(
    "tx_id",
    [
        "A" * 64,
        "a" * 63,
        "a" * 65,
        "g" * 64,
        "",
        " " + "a" * 63,
        None,
        123,
        b"a" * 64,
        "../" + "a" * 61,
    ],
)
async def test_decode_rejects_bad_tx_id(tx_id: Any) -> None:
    async with _client(_rest_handler({})) as client:
        with pytest.raises(InvalidKaspaInputError):
            await decode_kaspa_tx(tx_id, network=TN10, http_client=client)
        with pytest.raises(InvalidKaspaInputError):
            await decode_kcc20_tx(tx_id, network=TN10, http_client=client)


@pytest.mark.parametrize("network", ["kaspa:testnet-11", "mainnet", None, 5])
async def test_decode_kaspa_tx_rejects_network(network: Any) -> None:
    async with _client(_rest_handler({})) as client:
        with pytest.raises(UnsupportedNetworkError):
            await decode_kaspa_tx(_txid(1), network=network, http_client=client)


async def test_decode_404_maps_to_not_found() -> None:
    async with _client(_rest_handler({"detail": "Transaction not found"}, status=404)) as client:
        with pytest.raises(KaspaTxNotFoundError):
            await decode_kaspa_tx(_txid(1), network=TN10, http_client=client)
        with pytest.raises(KaspaTxNotFoundError):
            await decode_kcc20_tx(_txid(1), network=TN10, http_client=client)


@pytest.mark.parametrize("status", [400, 429, 500, 502, 503])
async def test_decode_non_200_maps_to_upstream(status: int) -> None:
    async with _client(_rest_handler({}, status=status)) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kaspa_tx(_txid(1), network=TN10, http_client=client)


async def test_decode_malformed_json_maps_to_upstream() -> None:
    async with _client(_rest_handler(None, raw_body=b"{not json")) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kaspa_tx(_txid(1), network=TN10, http_client=client)
    async with _client(_rest_handler([1, 2, 3])) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kaspa_tx(_txid(1), network=TN10, http_client=client)


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.ConnectError("down"), httpx.RemoteProtocolError("x")])
async def test_decode_transport_errors_map_to_upstream(exc: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    async with _client(handler) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kaspa_tx(_txid(1), network=TN10, http_client=client)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.__setitem__("transaction_id", "f" * 64),
        lambda t: t.__setitem__("inputs", None),
        lambda t: t.__setitem__("outputs", {}),
        lambda t: t["outputs"].append(copy.deepcopy(t["outputs"][0])),
        lambda t: t["inputs"].append(copy.deepcopy(t["inputs"][0])),
        lambda t: t["outputs"][0].__setitem__("amount", True),
        lambda t: t["outputs"][0].__setitem__("amount", -5),
        lambda t: t["outputs"][0].__setitem__("script_public_key", "xyz"),
        lambda t: t["outputs"][0].__setitem__("index", True),
        lambda t: t["inputs"][0].__setitem__("signature_script", "abc"),
        lambda t: t["inputs"][0].__setitem__("previous_outpoint_amount", False),
        lambda t: t["inputs"].__setitem__(0, "x"),
        lambda t: t.__setitem__("mass", "abc"),
    ],
)
async def test_decode_malformed_tx_reply_fails_closed(mutate: Callable[[dict[str, Any]], Any]) -> None:
    txid = _txid(13)
    tx = _plain_tx(txid)
    mutate(tx)
    async with _client(_rest_handler(tx)) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kaspa_tx(txid, network=TN10, http_client=client)


async def test_decode_kaspa_tx_live_fixture() -> None:
    tx = _fixture("transfer_p2sh_06cfa69e.json")
    txid = tx["transaction_id"]
    async with _client(_rest_handler(tx)) as client:
        decoded = await decode_kaspa_tx(txid, network=TN10, http_client=client)
    assert len(decoded.inputs) == 2
    assert len(decoded.outputs) == 4
    assert decoded.total_input_sompi == 100000000 + 872215764019
    assert decoded.fee_sompi == decoded.total_input_sompi - decoded.total_output_sompi


# ---------------------------------------------------------------------------------------------- decode_kcc20_tx


@pytest.mark.parametrize("network", [MAINNET, "kaspa:testnet-11", None, 1])
async def test_kcc20_is_testnet_10_only(network: Any) -> None:
    async with _client(_rest_handler({})) as client:
        with pytest.raises(UnsupportedNetworkError, match="Testnet-10 only"):
            await decode_kcc20_tx(_txid(1), network=network, http_client=client)


@pytest.mark.parametrize(
    ("name", "leaders", "delegators"),
    [
        ("transfer_p2sh_06cfa69e.json", [0], []),
        ("transfer_p2sh_and_p2pk_021cc1bc.json", [0], []),
        ("transfer_varying_sompi_8fef557f.json", [1], []),
        ("merge_dagdex_payload_427db3b3.json", [0], [1, 2]),
    ],
)
async def test_kcc20_decodes_live_fixtures(name: str, leaders: list[int], delegators: list[int]) -> None:
    tx = _fixture(name)
    txid = tx["transaction_id"]
    seen: list[str] = []
    async with _client(_rest_handler(tx, seen=seen)) as client:
        decoded = await decode_kcc20_tx(txid, network=TN10, http_client=client)
    assert seen == [
        f"https://api-tn10.kaspa.org/transactions/{txid}?inputs=true&outputs=true&resolve_previous_outpoints=light"
    ]
    assert decoded.network == TN10
    assert decoded.is_accepted is True
    assert decoded.is_kcc20 is True
    assert decoded.covenant_id == KUSDT
    assert decoded.known_token == "kUSDT"
    assert decoded.template_hash == "9703112ee6e3555107cd168858992b77d3b74f655205b2b463b1f9ec2ec73cf7"
    assert decoded.dispatch_tag == "79c71c23"
    assert decoded.leader_input_indices == leaders
    roles = {i.index: i.role for i in decoded.inputs_decoded}
    assert sorted(k for k, v in roles.items() if v == "delegator") == delegators
    kusdt_outputs = [o for o in decoded.outputs_decoded if o.covenant_id == KUSDT]
    assert kusdt_outputs
    for out in kusdt_outputs:
        assert out.is_kcc20 is True
        assert out.state_matches_script is True
        assert out.state is not None
    leader = next(i for i in decoded.inputs_decoded if i.role == "leader")
    assert sorted(o.next_state_index for o in kusdt_outputs if o.next_state_index is not None) == list(
        range(len(leader.next_states))
    )
    assert sum(o.state.amount_units for o in kusdt_outputs if o.state is not None) == sum(
        s.amount_units for s in leader.next_states
    )


async def test_kcc20_plain_kas_tx_is_not_kcc20() -> None:
    txid = _txid(20)
    async with _client(_rest_handler(_plain_tx(txid))) as client:
        decoded = await decode_kcc20_tx(txid, network=TN10, http_client=client)
    assert decoded.is_kcc20 is False
    assert decoded.known_token is None
    assert decoded.covenant_id is None
    assert decoded.dispatch_tag is None
    assert all(not i.is_kcc20 and i.parse_error is None for i in decoded.inputs_decoded)


async def test_kcc20_tampered_output_script_is_reported_unmatched() -> None:
    tx = _fixture("transfer_p2sh_06cfa69e.json")
    txid = tx["transaction_id"]
    target = next(o for o in tx["outputs"] if o["index"] == 0)
    target["script_public_key"] = target["script_public_key"][:6] + "ff" + target["script_public_key"][8:]
    async with _client(_rest_handler(tx)) as client:
        decoded = await decode_kcc20_tx(txid, network=TN10, http_client=client)
    out0 = next(o for o in decoded.outputs_decoded if o.index == 0)
    assert out0.state_matches_script is False
    assert out0.next_state_index == 0


async def test_kcc20_other_covenant_is_not_kusdt() -> None:
    tx = _fixture("transfer_p2sh_06cfa69e.json")
    txid = tx["transaction_id"]
    other = "12" * 32
    for coll in (tx["inputs"], tx["outputs"]):
        for item in coll:
            if item.get("covenant_id") == KUSDT:
                item["covenant_id"] = other
    async with _client(_rest_handler(tx)) as client:
        decoded = await decode_kcc20_tx(txid, network=TN10, http_client=client)
    assert decoded.is_kcc20 is True
    assert decoded.known_token is None
    assert decoded.covenant_id == other


async def test_kcc20_malformed_covenant_id_fails_closed() -> None:
    tx = _fixture("transfer_p2sh_06cfa69e.json")
    txid = tx["transaction_id"]
    tx["outputs"][0]["covenant_id"] = 12345
    async with _client(_rest_handler(tx)) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kcc20_tx(txid, network=TN10, http_client=client)


async def test_kcc20_duplicate_output_index_fails_closed() -> None:
    tx = _fixture("transfer_p2sh_06cfa69e.json")
    txid = tx["transaction_id"]
    tx["outputs"].append(copy.deepcopy(tx["outputs"][0]))
    async with _client(_rest_handler(tx)) as client:
        with pytest.raises(KaspaUpstreamError):
            await decode_kcc20_tx(txid, network=TN10, http_client=client)


# ---------------------------------------------------------------------------------------------- diff


def _item(n: int, index: int, amount: int, block_daa: int, virtual: int = 1000) -> KaspaUtxoItem:
    return KaspaUtxoItem(
        tx_id=_txid(n),
        output_index=index,
        amount_sompi=amount,
        block_daa_score=block_daa,
        is_coinbase=False,
        confirmations_daa=max(0, virtual - block_daa),
        script_public_key_hex="20" + "11" * 32 + "ac",
        script_version=0,
    )


def test_diff_incoming_confirmed_outgoing_lifecycle() -> None:
    a = _item(1, 0, 100, 995)
    snap0, events0 = diff_address_utxo_snapshot({}, [a], 1000)
    assert [e.event_type for e in events0] == ["utxo.incoming"]
    assert events0[0].event_id == f"utxo.incoming:{_txid(1)}:0"
    assert snap0[f"{_txid(1)}:0"]["confirmed_notified"] is False

    snap1, events1 = diff_address_utxo_snapshot(snap0, [a], 1005)
    assert [e.event_type for e in events1] == ["utxo.confirmed"]
    assert events1[0].confirmations_daa == 10
    assert snap1[f"{_txid(1)}:0"]["confirmed_notified"] is True

    snap2, events2 = diff_address_utxo_snapshot(snap1, [a], 1010)
    assert events2 == []

    snap3, events3 = diff_address_utxo_snapshot(snap2, [], 1011)
    assert [e.event_type for e in events3] == ["utxo.outgoing"]
    assert snap3 == {}


def test_diff_new_and_already_confirmed_emits_both_once() -> None:
    a = _item(1, 0, 100, 900)
    snap, events = diff_address_utxo_snapshot({}, [a, a], 1000)
    assert [e.event_type for e in events] == ["utxo.incoming", "utxo.confirmed"]
    _, again = diff_address_utxo_snapshot(snap, [a], 1001)
    assert again == []


def test_diff_unknown_virtual_daa_skips_confirmed_and_keeps_flags() -> None:
    a = _item(1, 0, 100, 900)
    snap0, _ = diff_address_utxo_snapshot({}, [a], 901)
    snap1, events = diff_address_utxo_snapshot(snap0, [a], None)
    assert events == []
    assert snap1[f"{_txid(1)}:0"]["confirmed_notified"] is False
    _, events2 = diff_address_utxo_snapshot(snap1, [a], 1000)
    assert [e.event_type for e in events2] == ["utxo.confirmed"]


def test_diff_is_deterministic_and_does_not_mutate_input() -> None:
    items = [_item(3, 0, 3, 990), _item(1, 1, 1, 980), _item(2, 0, 2, 999)]
    prev: dict[str, dict[str, Any]] = {}
    snap_a, events_a = diff_address_utxo_snapshot(prev, items, 1000)
    snap_b, events_b = diff_address_utxo_snapshot(prev, list(reversed(items)), 1000)
    assert snap_a == snap_b
    assert events_a == events_b
    assert prev == {}
    before = copy.deepcopy(snap_a)
    diff_address_utxo_snapshot(snap_a, [], 1000)
    assert snap_a == before
    assert [e.block_daa_score for e in events_a if e.event_type == "utxo.incoming"] == [980, 990, 999]


def test_diff_snapshot_is_capped_to_newest() -> None:
    items = [_item(i + 1, 0, 1, 10_000 + i) for i in range(l1.MAX_SNAPSHOT_OUTPOINTS + 25)]
    snap, events = diff_address_utxo_snapshot({}, items, 20_000)
    assert len(snap) == l1.MAX_SNAPSHOT_OUTPOINTS
    assert min(v["block_daa_score"] for v in snap.values()) == 10_025
    # Only the tracked newest window is diffed, so older outpoints outside it emit nothing.
    assert len(events) == 2 * l1.MAX_SNAPSHOT_OUTPOINTS


@pytest.mark.parametrize(
    "prev",
    [
        [],
        {"bad": {}},
        {f"{'A' * 64}:0": {"amount_sompi": 1, "block_daa_score": 1}},
        {f"{'a' * 64}:01": {"amount_sompi": 1, "block_daa_score": 1}},
        {f"{'a' * 64}:0": "x"},
        {f"{'a' * 64}:0": {"amount_sompi": True, "block_daa_score": 1}},
        {f"{'a' * 64}:0": {"amount_sompi": 1, "block_daa_score": True}},
        {f"{'a' * 64}:0": {"amount_sompi": -1, "block_daa_score": 1}},
        {f"{'a' * 64}:0": {"amount_sompi": 1, "block_daa_score": 1, "confirmed_notified": 1}},
        {f"{'a' * 64}:0": {"amount_sompi": 1, "block_daa_score": 1, "output_index": 3}},
    ],
)
def test_diff_rejects_malformed_snapshot(prev: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        diff_address_utxo_snapshot(prev, [], 1000)


@pytest.mark.parametrize("virtual", [True, -1, "1000", 1.5])
def test_diff_rejects_bad_virtual_daa(virtual: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        diff_address_utxo_snapshot({}, [], virtual)


@pytest.mark.parametrize("min_conf", [True, -1, 100_001, None])
def test_diff_rejects_bad_min_confirmations(min_conf: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        diff_address_utxo_snapshot({}, [], 1000, min_confirmations=min_conf)


@pytest.mark.parametrize("current", ["x", None, [{"tx_id": "a"}], [1]])
def test_diff_rejects_bad_current_utxos(current: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        diff_address_utxo_snapshot({}, current, 1000)


def test_diff_rejects_conflicting_duplicate_current_outpoints() -> None:
    with pytest.raises(InvalidKaspaInputError):
        diff_address_utxo_snapshot({}, [_item(1, 0, 5, 900), _item(1, 0, 6, 900)], 1000)


def test_diff_min_confirmations_zero_confirms_immediately() -> None:
    a = _item(1, 0, 100, 1000)
    _, events = diff_address_utxo_snapshot({}, [a], 1000, min_confirmations=0)
    assert [e.event_type for e in events] == ["utxo.incoming", "utxo.confirmed"]


def test_error_hierarchy() -> None:
    assert issubclass(UnsupportedNetworkError, ValueError)
    assert issubclass(InvalidKaspaInputError, ValueError)
    assert issubclass(KaspaTxNotFoundError, LookupError)
    assert issubclass(KaspaUpstreamError, RuntimeError)


# ---------------------------------------------------------------------------------------------- Round 2 regressions


def test_diff_multi_poll_above_cap_emits_no_false_events() -> None:
    items = [_item(i + 1, 0, 1_000 + i, 10_000 + i) for i in range(l1.MAX_SNAPSHOT_OUTPOINTS + 300)]
    snap1, events1 = diff_address_utxo_snapshot({}, items, 20_000)
    assert len(snap1) == l1.MAX_SNAPSHOT_OUTPOINTS
    assert len(events1) == 2 * l1.MAX_SNAPSHOT_OUTPOINTS
    snap2, events2 = diff_address_utxo_snapshot(snap1, list(reversed(items)), 20_000)
    assert events2 == []
    assert snap2 == snap1
    snap3, events3 = diff_address_utxo_snapshot(snap2, items, 20_001)
    assert events3 == []
    assert snap3 == snap1


def test_diff_above_cap_reports_only_real_changes_inside_window() -> None:
    items = [_item(i + 1, 0, 1_000 + i, 10_000 + i) for i in range(l1.MAX_SNAPSHOT_OUTPOINTS + 10)]
    snap1, _ = diff_address_utxo_snapshot({}, items, 20_000)
    newest_spent = [it for it in items if it.tx_id != _txid(l1.MAX_SNAPSHOT_OUTPOINTS + 10)]
    snap2, events2 = diff_address_utxo_snapshot(snap1, newest_spent, 20_000)
    kinds = sorted(e.event_type for e in events2)
    # The newest outpoint was spent: one outgoing, and the newest previously untracked older one enters the window.
    assert kinds == ["utxo.confirmed", "utxo.incoming", "utxo.outgoing"]
    assert next(e for e in events2 if e.event_type == "utxo.outgoing").tx_id == _txid(l1.MAX_SNAPSHOT_OUTPOINTS + 10)
    _, events3 = diff_address_utxo_snapshot(snap2, newest_spent, 20_000)
    assert events3 == []


def test_diff_normalizes_uppercase_tx_id_across_polls() -> None:
    lower = _item(0xABCDEF, 0, 500, 990)
    upper = lower.model_copy(update={"tx_id": lower.tx_id.upper()})
    snap1, events1 = diff_address_utxo_snapshot({}, [upper], 995)
    assert list(snap1) == [f"{lower.tx_id}:0"]
    assert events1[0].tx_id == lower.tx_id
    snap2, events2 = diff_address_utxo_snapshot(snap1, [upper], 995)
    assert events2 == []
    _, events3 = diff_address_utxo_snapshot(snap2, [lower], 1_000)
    assert [e.event_type for e in events3] == ["utxo.confirmed"]
    _, events4 = diff_address_utxo_snapshot(snap1, [], 995)
    assert [e.event_id for e in events4] == [f"utxo.outgoing:{lower.tx_id}:0"]


def test_diff_uppercase_and_lowercase_duplicates_count_once() -> None:
    lower = _item(0xABC, 1, 500, 990)
    upper = lower.model_copy(update={"tx_id": lower.tx_id.upper()})
    snap, events = diff_address_utxo_snapshot({}, [lower, upper], 991)
    assert len(snap) == 1
    assert [e.event_type for e in events] == ["utxo.incoming"]


@pytest.mark.parametrize(
    "updates",
    [
        {"tx_id": "zz" + "a" * 62},
        {"tx_id": "a" * 63},
        {"tx_id": "a" * 65},
        {"tx_id": "a" * 63 + " "},
        {"output_index": -1},
        {"output_index": (1 << 32)},
    ],
)
def test_diff_rejects_malformed_item_tx_id_or_index(updates: dict[str, Any]) -> None:
    item = KaspaUtxoItem.model_construct(**{**_item(1, 0, 500, 990).model_dump(), **updates})
    with pytest.raises(InvalidKaspaInputError):
        diff_address_utxo_snapshot({}, [item], 1000)


def _stored(n: int, block_daa: int) -> tuple[str, dict[str, Any]]:
    return f"{_txid(n)}:0", {
        "tx_id": _txid(n),
        "output_index": 0,
        "amount_sompi": 10,
        "block_daa_score": block_daa,
        "is_coinbase": False,
        "confirmed_notified": True,
    }


def test_diff_bounds_oversized_prev_snapshot_without_outgoing_flood() -> None:
    total = l1.MAX_SNAPSHOT_OUTPOINTS + 500
    prev = dict(_stored(i + 1, 10_000 + i) for i in range(total))
    before = copy.deepcopy(prev)
    current = [_item(i + 1, 0, 10, 10_000 + i) for i in range(total)]
    snap, events = diff_address_utxo_snapshot(prev, current, 20_000)
    assert events == []
    assert len(snap) == l1.MAX_SNAPSHOT_OUTPOINTS
    assert prev == before
    # An oversized snapshot whose address is now empty emits at most MAX_SNAPSHOT_OUTPOINTS outgoing events.
    _, gone = diff_address_utxo_snapshot(prev, [], 20_000)
    assert len(gone) == l1.MAX_SNAPSHOT_OUTPOINTS
    assert {e.event_type for e in gone} == {"utxo.outgoing"}


async def test_fetch_for_watch_returns_up_to_cap_newest_first() -> None:
    count = 1500
    entries = [_entry(_txid(i + 1), 0, 1_000 + i, 5_000 + i) for i in range(count)]
    engine = FakeEngine(entries, virtual=9_000)
    items, virtual = await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=engine, network=TN10)
    assert virtual == 9_000
    assert len(items) == count
    assert [it.block_daa_score for it in items[:3]] == [5_000 + count - 1, 5_000 + count - 2, 5_000 + count - 3]
    assert engine.calls == [TN10_ADDRESS]

    big = [_entry(_txid(i + 1), 0, 1_000 + i, 5_000 + i) for i in range(2_300)]
    items, _ = await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=FakeEngine(big, virtual=9_000), network=TN10)
    assert len(items) == l1.MAX_SNAPSHOT_OUTPOINTS
    assert min(it.block_daa_score for it in items) == 5_000 + 300
    items, _ = await fetch_address_utxos_for_watch(
        TN10_ADDRESS, engine=FakeEngine(big, virtual=9_000), network=TN10, max_outpoints=750
    )
    assert len(items) == 750


async def test_fetch_for_watch_feeds_diff_without_false_spend_events() -> None:
    entries = [_entry(_txid(i + 1), 0, 1_000 + i, 5_000 + i) for i in range(1_200)]
    engine = FakeEngine(entries, virtual=9_000)
    items, virtual = await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=engine, network=TN10)
    snap1, events1 = diff_address_utxo_snapshot({}, items, virtual)
    assert sum(1 for e in events1 if e.event_type == "utxo.incoming") == 1_200
    items2, virtual2 = await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=engine, network=TN10)
    _, events2 = diff_address_utxo_snapshot(snap1, items2, virtual2)
    assert events2 == []
    # Contrast: the 500 capped inspect list would look like 700 spends.
    summary = await inspect_address_utxos(TN10_ADDRESS, engine=engine, network=TN10, limit=500)
    _, wrong = diff_address_utxo_snapshot(snap1, summary.utxos, summary.virtual_daa_score)
    assert sum(1 for e in wrong if e.event_type == "utxo.outgoing") == 700


async def test_fetch_for_watch_dedupes_and_handles_digit_strings() -> None:
    dup = _entry(_txid(1), 0, "700000", "1000")
    items, virtual = await fetch_address_utxos_for_watch(
        MAINNET_ADDRESS, engine=FakeEngine([dup, copy.deepcopy(dup)], virtual="1100"), network=MAINNET
    )
    assert len(items) == 1
    assert items[0].amount_sompi == 700000
    assert virtual == 1100


async def test_fetch_for_watch_multi_poll_above_cap() -> None:
    entries = [_entry(_txid(i + 1), 0, 1_000 + i, 5_000 + i) for i in range(2_400)]
    engine = FakeEngine(entries, virtual=9_000)
    items, virtual = await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=engine, network=TN10)
    snap, _ = diff_address_utxo_snapshot({}, items, virtual)
    for _ in range(2):
        items, virtual = await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=engine, network=TN10)
        snap, events = diff_address_utxo_snapshot(snap, items, virtual)
        assert events == []


@pytest.mark.parametrize("cap", [0, -1, 2001, True, False, 2.0, "5", None])
async def test_fetch_for_watch_rejects_bad_cap(cap: Any) -> None:
    with pytest.raises(InvalidKaspaInputError):
        await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=FakeEngine(), network=TN10, max_outpoints=cap)


async def test_fetch_for_watch_accepts_boundary_caps() -> None:
    for cap in (1, 2000):
        await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=FakeEngine(), network=TN10, max_outpoints=cap)


async def test_fetch_for_watch_rejects_network_and_address() -> None:
    with pytest.raises(UnsupportedNetworkError):
        await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=FakeEngine(), network="kaspa:testnet-11")
    for address, network in ((MAINNET_ADDRESS, TN10), (TN10_ADDRESS, MAINNET), (None, TN10), ("kaspatest:x", TN10)):
        with pytest.raises(InvalidKaspaInputError):
            await fetch_address_utxos_for_watch(address, engine=FakeEngine(), network=network)  # type: ignore[arg-type]


async def test_fetch_for_watch_node_errors_map_to_upstream() -> None:
    with pytest.raises(KaspaUpstreamError):
        await fetch_address_utxos_for_watch(
            TN10_ADDRESS, engine=FakeEngine(utxo_error=RuntimeError("down")), network=TN10
        )
    with pytest.raises(KaspaUpstreamError):
        await fetch_address_utxos_for_watch(
            TN10_ADDRESS, engine=FakeEngine(dag_error=RuntimeError("down")), network=TN10
        )
    bad = _entry(_txid(1), 0, True)
    with pytest.raises(KaspaUpstreamError):
        await fetch_address_utxos_for_watch(TN10_ADDRESS, engine=FakeEngine([bad]), network=TN10)
