"""Merchant close (2- vs 3-output rule, 0.4 KAS threshold, local signing) and the `kasgate-channel` CLI."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, ClassVar

import kaspa
import pytest
from channels_support import (
    API_KEY,
    BUYER_KEY,
    BUYER_PUB,
    CAPACITY,
    MERCHANT_PUB,
    OTHER_PUB,
    SLUG,
    FakeChain,
    FakeGateway,
)
from conftest import MERCHANT_KEY, OTHER_KEY, TREASURY
from typing_extensions import Self

import kasgate_client.channel_cli as cli
import kasgate_client.channel_protocol as cp
from kasgate_client import (
    ChannelBuyer,
    ChannelMerchant,
    ChannelNetworkError,
    ChannelNotClosableError,
    ChannelProtocolError,
    ChannelSnapshotMissingError,
    ChannelStateError,
    ChannelTransactionError,
    ConfigurationError,
    voucher_digest,
)

MIN_OUT = 20_000_000
MAX_MINER_FEE = 2_000_000


def p2pk(pub: str) -> str:
    return "20" + pub + "ac"


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.chain = FakeChain()
        self.chain.fund_wallet()
        self.gw = FakeGateway(self.chain)
        self.tmp_path = tmp_path
        self.cid = ""

    async def open(self, capacity: int = CAPACITY) -> None:
        async with ChannelBuyer(
            BUYER_KEY,
            "http://gw.test",
            state_dir=self.tmp_path / "b",
            chain=self.chain,
            http_client=self.gw.client(),
        ) as buyer:
            self.cid = (await buyer.open(SLUG, capacity)).covenant_id

    def voucher(self, sequence: int, settled: int, key: str = BUYER_KEY) -> None:
        """Make the gateway report `(sequence, settled)` with a real buyer signature (price rules bypassed here)."""
        sig = cp.sign_digest_bip340(
            voucher_digest(bytes.fromhex(self.cid), sequence, settled),
            kaspa.PrivateKey(key),
        )
        self.gw.channels[self.cid].update(
            last_sequence=sequence,
            last_settled_sompi=settled,
            last_voucher_sig=sig.hex(),
        )

    def merchant(self, key: str = MERCHANT_KEY, **kwargs: Any) -> ChannelMerchant:
        return ChannelMerchant(
            "http://gw.test",
            kwargs.pop("api_key", API_KEY),
            merchant_private_key_hex=key,
            chain=self.chain,
            http_client=self.gw.client(),
            **kwargs,
        )


@pytest.fixture
async def env(tmp_path: Path) -> Env:
    e = Env(tmp_path)
    await e.open()
    return e


def outputs_of(tx: Any) -> list[tuple[int, str]]:
    return [
        (o["value"], o["scriptPublicKey"]["script"]) for o in tx.to_dict()["outputs"]
    ]


# ------------------------------------------------------------------------------------------- close


async def test_close_with_change_builds_three_outputs_and_signs_locally(
    env: Env,
) -> None:
    env.voucher(3, 180_000_000)
    async with env.merchant() as merchant:
        result = await merchant.close(env.cid)
    fee = cp.close_fee(180_000_000)
    remainder = CAPACITY - 180_000_000
    (tx,) = env.chain.submitted[1:]  # [0] is the funding tx
    outs = outputs_of(tx)
    assert result.outputs == 3 and result.txid == str(tx.id) and result.sequence == 3
    assert outs[0] == (180_000_000 - fee, p2pk(MERCHANT_PUB))  # merchant
    assert outs[1] == (
        fee,
        kaspa.pay_to_address_script(kaspa.Address(TREASURY)).script,
    )  # treasury fee
    assert outs[2][1] == p2pk(BUYER_PUB)  # buyer change
    assert (
        outs[2][0] >= remainder - MAX_MINER_FEE and outs[2][0] < remainder
    )  # covenant: change >= remainder - max fee
    assert (
        sum(v for v, _ in outs) < CAPACITY
        and CAPACITY - sum(v for v, _ in outs) <= MAX_MINER_FEE
    )
    data = tx.to_dict()
    assert (
        len(data["inputs"]) == 1
        and data["inputs"][0]["previousOutpoint"]["transactionId"]
        == env.chain.submitted[0].id.__str__()
    )
    sigscript = bytes.fromhex(data["inputs"][0]["signatureScript"])
    assert (
        cp.CLOSE_DISPATCH_TAG in sigscript
        and cp.redeem_script(
            cp.ChannelParams.model_validate(env.gw.params.model_dump(mode="json")),
            BUYER_PUB,
        )
        in sigscript
    )
    assert (
        bytes.fromhex(env.gw.channels[env.cid]["last_voucher_sig"]) in sigscript
    )  # the buyer's voucher sig is revealed


async def test_legacy_150bps_channel_still_pays_and_closes_at_its_agreed_rate(
    tmp_path: Path,
) -> None:
    """A channel funded on the earlier 1.5 % covenant before the gateway moved new opens to 1.0 % keeps working."""
    env = Env(tmp_path)
    env.gw.legacy_150bps_opens = True  # the gateway before the upgrade
    await env.open(3_000_000_000)
    assert env.gw.close_fee_bps(env.gw.channels[env.cid]) == cp.LEGACY_CLOSE_FEE_BPS
    env.gw.legacy_150bps_opens = False  # upgraded gateway: params now pin the 1.0 % covenant
    settled = 2_500_000_000
    env.voucher(3, settled)
    async with env.merchant() as merchant:
        result = await merchant.close(env.cid)
    fee = cp.close_fee(settled, cp.LEGACY_CLOSE_FEE_BPS)
    assert fee == 37_500_000 and cp.close_fee(settled) == 25_000_000  # 1.5 %, not the new 1.0 %
    (tx,) = env.chain.submitted[1:]
    outs = outputs_of(tx)
    assert result.treasury_fee_sompi == fee and result.merchant_sompi == settled - fee
    assert outs[0] == (settled - fee, p2pk(MERCHANT_PUB))
    assert outs[1] == (fee, kaspa.pay_to_address_script(kaspa.Address(TREASURY)).script)
    legacy_params = cp.ChannelParams.model_validate(
        {**env.gw.params.model_dump(mode="json"), "source_sha256": cp.LEGACY_SOURCE_SHA256}
    )
    sigscript = bytes.fromhex(tx.to_dict()["inputs"][0]["signatureScript"])
    assert cp.redeem_script(legacy_params, BUYER_PUB) in sigscript  # spent with the legacy redeem script


async def test_new_channel_closes_at_100_bps(tmp_path: Path) -> None:
    env = Env(tmp_path)
    await env.open(3_000_000_000)
    assert env.gw.close_fee_bps(env.gw.channels[env.cid]) == cp.CLOSE_FEE_BPS == 100
    settled = 2_500_000_000
    env.voucher(3, settled)
    async with env.merchant() as merchant:
        result = await merchant.close(env.cid)
    assert result.treasury_fee_sompi == cp.close_fee(settled) == 25_000_000  # 1.0 %
    assert result.merchant_sompi == settled - 25_000_000


@pytest.mark.parametrize(
    ("remainder", "outputs"),
    [
        (
            MIN_OUT + MAX_MINER_FEE,
            3,
        ),  # 22_000_000: exactly the threshold -> change output required
        (MIN_OUT + MAX_MINER_FEE - 1, 2),  # one sompi less -> exactly two outputs
        (MIN_OUT, 2),
        (MIN_OUT + MAX_MINER_FEE + 1, 3),
        (200_000_000, 3),
    ],
)
async def test_close_output_rule_boundary(
    env: Env, remainder: int, outputs: int
) -> None:
    settled = CAPACITY - remainder
    env.voucher(2, settled)
    async with env.merchant() as merchant:
        plan, _ = await merchant.plan_close(env.cid)
    assert plan.outputs == outputs == len(outputs_of(plan.tx))
    fee = cp.close_fee(settled)
    outs = outputs_of(plan.tx)
    assert outs[0] == (settled - fee, p2pk(MERCHANT_PUB)) and outs[1][0] == fee
    if outputs == 3:
        assert outs[2][0] >= remainder - MAX_MINER_FEE
        assert plan.miner_fee_sompi == remainder - outs[2][0] <= MAX_MINER_FEE
    else:
        assert (
            plan.miner_fee_sompi == remainder and plan.buyer_change_sompi == 0
        )  # the contract forces this


@pytest.mark.parametrize(
    ("settled", "ok"), [(39_999_999, False), (40_000_000, True), (40_000_001, True)]
)
async def test_close_threshold_is_0_4_kas(env: Env, settled: int, ok: bool) -> None:
    env.voucher(1, settled)
    async with env.merchant() as merchant:
        if ok:
            result = await merchant.close(env.cid)
            assert (
                result.merchant_sompi
                == settled - 20_000_000
                == 20_000_000 + (settled - 40_000_000)
            )
        else:
            with pytest.raises(ChannelNotClosableError, match="0.4 KAS"):
                await merchant.close(env.cid)
            assert len(env.chain.submitted) == 1  # nothing broadcast


async def test_close_refuses_unverifiable_or_inconsistent_vouchers(env: Env) -> None:
    async with env.merchant() as merchant:
        with pytest.raises(ChannelNotClosableError, match="no accepted voucher"):
            await merchant.close(env.cid)
        env.voucher(1, 60_000_000, key=OTHER_KEY)  # signed by someone else
        with pytest.raises(ChannelProtocolError, match="signature"):
            await merchant.close(env.cid)
        env.voucher(1, 60_000_000)
        env.gw.voucher_tweak = {
            "settled_sompi": 90_000_000
        }  # channel says 0.6 KAS, the served voucher 0.9 KAS
        with pytest.raises(ChannelProtocolError, match="does not match"):
            await merchant.close(env.cid)
        env.gw.voucher_tweak = {"covenant_id": "ab" * 32}
        with pytest.raises(ChannelProtocolError, match="another covenant"):
            await merchant.close(env.cid)
        env.gw.voucher_tweak = {}
        env.voucher(1, CAPACITY + 1)
        with pytest.raises(ChannelProtocolError, match="capacity"):
            await merchant.close(env.cid)
        env.voucher(1, 60_000_000)
        env.gw.status = "closed"
        with pytest.raises(ChannelNotClosableError, match="closed"):
            await merchant.close(env.cid)
    assert len(env.chain.submitted) == 1


async def test_close_refuses_the_wrong_merchant_key_and_wrong_onchain_state(
    env: Env,
) -> None:
    env.voucher(2, 200_000_000)
    async with env.merchant(key=OTHER_KEY) as wrong:
        with pytest.raises(ChannelStateError, match="merchant"):
            await wrong.close(env.cid)
    async with env.merchant(api_key="kg_" + "b" * 40) as no_auth:
        with pytest.raises(ChannelProtocolError, match="401"):
            await no_auth.close(env.cid)
    env.gw.channels[env.cid]["capacity_sompi"] = CAPACITY + 1
    async with env.merchant() as merchant:
        with pytest.raises(ChannelProtocolError, match="differs"):
            await merchant.close(env.cid)
    env.gw.channels[env.cid]["capacity_sompi"] = CAPACITY
    env.gw.channels[env.cid]["funding_tx_id"] = "ee" * 32
    async with env.merchant() as merchant:
        with pytest.raises(ChannelStateError, match="not found"):
            await merchant.close(env.cid)
    assert len(env.chain.submitted) == 1


async def test_close_feerate_is_clamped_so_the_fee_never_exceeds_the_contract_cap(
    env: Env,
) -> None:
    from kasgate_client.channel_chain import MIN_RELAY_FEERATE, relay_mass

    env.voucher(2, 200_000_000)
    env.chain.rate = 1_000  # the estimator asks for far more than max_miner_fee allows
    async with env.merchant() as merchant:
        plan, _ = await merchant.plan_close(env.cid)
    assert plan.outputs == 3 and plan.miner_fee_sompi <= 2_000_000
    assert 1 < plan.feerate < 1_000
    assert plan.buyer_change_sompi == 300_000_000 - plan.miner_fee_sompi
    # a tiny estimate is raised to the node's relay floor (100 sompi/gram on the relay mass), never below it
    env.chain.rate = 1
    async with env.merchant() as merchant:
        cheap, _ = await merchant.plan_close(env.cid)
    assert cheap.miner_fee_sompi >= MIN_RELAY_FEERATE * relay_mass(cheap.tx)
    assert cheap.miner_fee_sompi < plan.miner_fee_sompi
    env.voucher(
        2, CAPACITY - 21_000_000
    )  # two-output close: remainder 0.21 KAS is the miner fee
    env.chain.rate = 100_000_000  # far more than the remainder can pay
    async with env.merchant() as merchant:
        with pytest.raises(ChannelTransactionError, match="two-output"):
            await merchant.close(env.cid)


async def test_the_key_never_leaves_the_machine(env: Env) -> None:
    env.voucher(2, 200_000_000)
    async with env.merchant() as merchant:
        await merchant.close(env.cid)
    wire = b"".join(
        r.url.raw_path + dict(r.headers).__repr__().encode() + r.content
        for r in env.gw.requests
    )
    assert MERCHANT_KEY.encode() not in wire
    # the gateway only ever saw GETs: it never receives a transaction
    assert {
        r.method for r in env.gw.requests if r.url.path.startswith("/v1/merchant")
    } == {"GET"}


def test_merchant_constructor_guards(tmp_path: Path) -> None:
    for name in ("mainnet", "kaspa:mainnet"):
        with pytest.raises(ChannelNetworkError, match="refused.*opt-in"):
            ChannelMerchant(
                "http://gw",
                API_KEY,
                merchant_private_key_hex=MERCHANT_KEY,
                network=name,
            )
        opted_in = ChannelMerchant(
            "http://gw",
            API_KEY,
            merchant_private_key_hex=MERCHANT_KEY,
            network=name,
            allow_mainnet=True,
        )
        assert opted_in.network == "mainnet"
    with pytest.raises(ConfigurationError):
        ChannelMerchant("http://gw", API_KEY)
    with pytest.raises(ConfigurationError):
        ChannelMerchant("http://gw", "", merchant_private_key_hex=MERCHANT_KEY)
    key_file = tmp_path / "m.key"
    key_file.write_text(MERCHANT_KEY + "\n")
    key_file.chmod(0o644)
    with pytest.raises(ConfigurationError, match="group/others"):
        ChannelMerchant("http://gw", API_KEY, merchant_key_file=key_file)
    ChannelMerchant(
        "http://gw", API_KEY, merchant_key_file=key_file, allow_insecure_key_file=True
    )
    key_file.chmod(0o600)
    ChannelMerchant("http://gw", API_KEY, merchant_key_file=key_file)
    with pytest.raises(ConfigurationError) as info:
        ChannelMerchant(
            "http://gw", API_KEY, merchant_key_file=tmp_path / "missing.key"
        )
    assert MERCHANT_KEY not in str(info.value)


# ------------------------------------------------------------------------------------------- CLI

CID = "ab" * 32


class FakeMerchant:
    created: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, gateway: str, api_key: str, **kwargs: Any) -> None:
        FakeMerchant.created.append({"gateway": gateway, "api_key": api_key, **kwargs})

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def close(self, channel_id: str) -> Any:
        from kasgate_client import CloseResult

        return CloseResult(
            channel_id, "cd" * 32, 3, 3, 180_000_000, 160_000_000, 20_000_000, 1, 2, 1
        )


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    FakeMerchant.created = []
    monkeypatch.setattr(cli, "ChannelMerchant", FakeMerchant)
    key_file = tmp_path / "merchant.key"
    key_file.write_text(MERCHANT_KEY)
    key_file.chmod(0o600)
    for name in (
        "KASGATE_MERCHANT_KEY_FILE",
        "KASGATE_API_KEY",
        "KASGATE_GATEWAY_URL",
        "KASGATE_ALLOW_MAINNET",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("KASGATE_MERCHANT_KEY_FILE", str(key_file))
    monkeypatch.setenv("KASGATE_API_KEY", API_KEY)
    return key_file


def test_cli_has_no_way_to_pass_a_key_on_the_command_line() -> None:
    parser = cli.build_parser()
    options = {
        opt
        for action in parser._subparsers._group_actions[0].choices["close"]._actions
        for opt in action.option_strings
    }  # type: ignore[union-attr]
    assert options == {"-h", "--help", "--channel-id", "--network", "--gateway"}
    source = Path(cli.__file__).read_text()
    assert "sys.argv" not in source and "private" not in source.lower().replace(
        "private key is", ""
    )


def test_cli_close_reads_the_key_only_from_the_env_file(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(
        [
            "close",
            "--channel-id",
            CID,
            "--network",
            "testnet-10",
            "--gateway",
            "http://gw.example",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    (made,) = FakeMerchant.created
    assert (
        made["merchant_key_file"] == str(cli_env)
        and made["gateway"] == "http://gw.example"
    )
    assert (
        made["network"] == "testnet-10"
        and made["api_key"] == API_KEY
        and "merchant_private_key_hex" not in made
    )
    printed = json.loads(out)
    assert printed["close_txid"] == "cd" * 32 and printed["outputs"] == 3
    assert MERCHANT_KEY not in out and API_KEY not in out


def test_cli_gateway_defaults_to_the_environment(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KASGATE_GATEWAY_URL", "http://from-env")
    assert cli.main(["close", "--channel-id", CID, "--network", "testnet-10"]) == 0
    assert FakeMerchant.created[0]["gateway"] == "http://from-env"


@pytest.mark.parametrize(
    "flag",
    ["--key", "--private-key", "--merchant-key", "--key-file", "--api-key", "-k"],
)
def test_cli_refuses_keys_on_argv_without_echoing_them(
    flag: str, cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as info:
        cli.main(
            [
                "close",
                "--channel-id",
                CID,
                "--network",
                "testnet-10",
                flag,
                MERCHANT_KEY,
            ]
        )
    assert info.value.code == 2
    captured = capsys.readouterr()
    assert MERCHANT_KEY not in captured.out + captured.err
    assert FakeMerchant.created == []


def test_cli_requires_the_key_file_variable_and_a_secure_file(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("KASGATE_MERCHANT_KEY_FILE")
    assert cli.main(["close", "--channel-id", CID, "--network", "testnet-10"]) == 2
    assert "KASGATE_MERCHANT_KEY_FILE" in capsys.readouterr().err
    monkeypatch.setenv("KASGATE_MERCHANT_KEY_FILE", str(cli_env))
    monkeypatch.delenv("KASGATE_API_KEY")
    assert cli.main(["close", "--channel-id", CID, "--network", "testnet-10"]) == 2
    assert FakeMerchant.created == []


def test_cli_rejects_bad_channel_ids_and_mainnet(
    cli_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["close", "--channel-id", "nope", "--network", "testnet-10"]) == 2
    monkeypatch.undo()  # use the real ChannelMerchant: the guard must fire before any I/O
    monkeypatch.setenv("KASGATE_MERCHANT_KEY_FILE", str(cli_env))
    monkeypatch.setenv("KASGATE_API_KEY", API_KEY)
    assert cli.main(["close", "--channel-id", CID, "--network", "mainnet"]) == 3
    assert "refused" in capsys.readouterr().err
    # With the opt-in the guard passes the network through; stop before any I/O (no gateway is contacted).
    seen: dict[str, object] = {}

    class StopBeforeIO:
        def __init__(self, *args: object, **kwargs: object) -> None:
            seen.update(kwargs)
            raise ChannelStateError("stopped before any I/O")

    monkeypatch.setattr(cli, "ChannelMerchant", StopBeforeIO)
    monkeypatch.setenv("KASGATE_ALLOW_MAINNET", "1")
    assert cli.main(["close", "--channel-id", CID, "--network", "mainnet"]) == 1
    assert seen["network"] == "mainnet" and seen["allow_mainnet"] is True


def test_cli_console_script_is_declared() -> None:
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    assert re.search(
        r'kasgate-channel\s*=\s*"kasgate_client\.channel_cli:main"', pyproject
    )
    assert "channel.sil" in pyproject  # shipped as package data
    assert os.access(cli.__file__, os.R_OK)


async def test_close_uses_the_snapshot_after_a_payout_rotation(env: Env) -> None:
    env.voucher(2, 200_000_000)
    env.gw.params = env.gw.params.model_copy(
        update={"merchant_pubkey": OTHER_PUB}
    )  # live params rotated after open
    async with env.merchant() as merchant:
        result = await merchant.close(env.cid)
    outs = outputs_of(env.chain.submitted[-1])
    assert result.outputs == 3 and outs[0][1] == p2pk(
        MERCHANT_PUB
    )  # paid to the snapshot's merchant key
    async with env.merchant(
        key=OTHER_KEY
    ) as rotated:  # the NEW key must not be able to close the old channel
        with pytest.raises(ChannelStateError, match="merchant"):
            await rotated.plan_close(env.cid)


@pytest.mark.parametrize(
    "missing",
    [
        ["merchant_pubkey"],
        ["script_public_key"],
        ["merchant_pubkey", "script_public_key"],
    ],
)
async def test_close_refuses_when_snapshot_fields_are_missing(
    env: Env, missing: list[str]
) -> None:
    env.voucher(2, 200_000_000)
    env.gw.channel_tweak = dict.fromkeys(missing)
    before = len(env.gw.requests)
    async with env.merchant() as merchant:
        with pytest.raises(ChannelSnapshotMissingError):
            await merchant.close(env.cid)
    assert len(env.chain.submitted) == 1
    assert all(
        r.url.path != "/v1/channels/params" for r in env.gw.requests[before:]
    )  # no fallback to live params


async def test_close_refuses_a_snapshot_script_mismatch(env: Env) -> None:
    env.voucher(2, 200_000_000)
    env.gw.channel_tweak = {"script_public_key": "0000aa20" + "11" * 32 + "87"}
    async with env.merchant() as merchant:
        with pytest.raises(
            ChannelProtocolError, match="differs from its script_public_key"
        ):
            await merchant.close(env.cid)
    assert len(env.chain.submitted) == 1


async def test_close_refuses_when_the_funded_utxo_script_differs(env: Env) -> None:
    env.voucher(2, 200_000_000)
    for items in env.chain.utxo_sets.values():
        for item in items:
            if item["utxoEntry"]["covenantId"] == env.cid:
                item["utxoEntry"]["scriptPublicKey"]["script"] = (
                    "aa20" + "22" * 32 + "87"
                )
    async with env.merchant() as merchant:
        with pytest.raises(ChannelProtocolError, match="UTXO script"):
            await merchant.close(env.cid)


async def test_two_output_close_warns_and_flags_dust_to_miner(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.voucher(
        2, CAPACITY - 21_000_000
    )  # remainder 0.21 KAS: whole remainder is miner fee
    with caplog.at_level("WARNING", logger="kasgate_client.channel_chain"):
        async with env.merchant() as merchant:
            result = await merchant.close(env.cid)
    assert (
        result.outputs == 2
        and result.miner_fee_sompi == 21_000_000
        and result.dust_to_miner
    )
    assert any("whole remainder" in r.message for r in caplog.records)
    env.voucher(3, 200_000_000)  # three outputs: no warning, no flag
    caplog.clear()
    async with env.merchant() as merchant:
        plan, _ = await merchant.plan_close(env.cid)
    assert not plan.dust_to_miner and not caplog.records


def test_cli_json_carries_dust_to_miner(
    cli_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["close", "--channel-id", CID, "--network", "testnet-10"]) == 0
    assert json.loads(capsys.readouterr().out)["dust_to_miner"] is False
    assert (
        "dust_to_miner"
        in cli.build_parser()
        ._subparsers._group_actions[0]
        .choices["close"]
        .format_help()
    )  # type: ignore[union-attr]


def test_coin_selection_is_deterministic_on_equal_amounts() -> None:
    import kaspa
    from channels_support import BUYER_ADDRESS, BUYER_KEY, entry

    from kasgate_client.channel_chain import build_funding_tx

    params = cp.ChannelParams.model_validate(
        __import__("channels_support").gateway_params().model_dump(mode="json")
    )
    redeem = cp.redeem_script(params, BUYER_PUB)
    spk = kaspa.pay_to_address_script(kaspa.Address(BUYER_ADDRESS))
    coins = [
        entry(f"{t:02x}" * 32, i, 600_000_000, BUYER_ADDRESS, spk)
        for t, i in [(5, 0), (1, 1), (1, 0), (9, 0)]
    ]
    first = build_funding_tx(
        coins, kaspa.PrivateKey(BUYER_KEY), BUYER_ADDRESS, redeem, 800_000_000, 1
    )
    for ordering in (coins[::-1], coins[2:] + coins[:2]):
        again = build_funding_tx(
            ordering, kaspa.PrivateKey(BUYER_KEY), BUYER_ADDRESS, redeem, 800_000_000, 1
        )
        assert str(again.tx.id) == str(first.tx.id)
    spent = [
        (i["previousOutpoint"]["transactionId"], i["previousOutpoint"]["index"])
        for i in first.tx.to_dict()["inputs"]
    ]
    assert spent == [
        ("01" * 32, 0),
        ("01" * 32, 1),
    ]  # equal amounts: (txid, index) order


# --------------------------------------------------------------------------------- close fee policy (real vector)

# The real TN10 channel 83ae7d7b… (capacity 0.5 KAS*1000, seq 3, settled 180_000_000) builds a 3-output close with
# mass 51_375 (KIP-9 storage mass dominates; sig script 638 B, redeem script 493 B). The estimator's rate was 100
# (priority AND normal bucket), which priced the close at 5_757_500 > max_miner_fee 2_000_000 and was refused.
REAL_CLOSE_MASS = 51_375
NODE_CLOSE_MASS = (
    8_022  # mass the explorer reports for the accepted live close bb63b4e3…5995
)


async def test_real_channel_close_is_priced_under_the_cap_and_above_min_relay(
    env: Env,
) -> None:
    from kasgate_client.channel_chain import (
        CONTRACT_BUDGET,
        MIN_RELAY_FEERATE,
        fee_mass,
        relay_mass,
    )

    env.voucher(3, 180_000_000)
    env.chain.rate = 100  # what TN10's estimator returns
    async with env.merchant() as merchant:
        plan, voucher = await merchant.plan_close(env.cid)
    assert plan.tx.mass == REAL_CLOSE_MASS
    weight = fee_mass(REAL_CLOSE_MASS, CONTRACT_BUDGET)
    assert weight == 57_575  # mass + 100 * 60 compute-budget grams + 200 slack
    assert plan.feerate == 2_000_000 // weight == 34
    assert (
        plan.miner_fee_sompi == 34 * weight == 1_957_550
    )  # as paid by the live close bb63b4e3…5995
    # relay mass: the node reported mass 8_022 for the real close (storage mass excluded); ours is an upper bound
    relay = relay_mass(plan.tx)
    assert NODE_CLOSE_MASS <= relay <= NODE_CLOSE_MASS + 200
    assert MIN_RELAY_FEERATE * relay <= plan.miner_fee_sompi <= 2_000_000
    assert plan.outputs == 3
    assert (plan.merchant_sompi, plan.treasury_fee_sompi) == (160_000_000, 20_000_000)
    assert plan.buyer_change_sompi == 500_000_000 - 180_000_000 - plan.miner_fee_sompi
    assert plan.buyer_change_sompi == 318_042_450
    assert [o["value"] for o in plan.tx.to_dict()["outputs"]] == [
        160_000_000,
        20_000_000,
        plan.buyer_change_sompi,
    ]
    assert not plan.dust_to_miner and voucher.settled_sompi == 180_000_000


async def test_close_at_the_022_kas_edge_keeps_three_outputs_and_pays_min_relay(
    env: Env,
) -> None:
    from kasgate_client.channel_chain import MIN_RELAY_FEERATE, relay_mass

    env.chain.rate = 1
    env.voucher(
        4, CAPACITY - 22_000_000
    )  # remainder exactly 0.22 KAS: still a 3-output close
    async with env.merchant() as merchant:
        edge, _ = await merchant.plan_close(env.cid)
    assert edge.outputs == 3
    assert edge.buyer_change_sompi >= 20_000_000 and not edge.dust_to_miner
    assert edge.miner_fee_sompi >= MIN_RELAY_FEERATE * relay_mass(edge.tx)
    assert edge.buyer_change_sompi == 22_000_000 - edge.miner_fee_sompi


def test_relay_mass_excludes_storage_and_counts_the_budget() -> None:
    import kaspa

    from kasgate_client import channel_chain as cc

    coin = {
        "address": "kaspatest:qzhpp7hvewqwgaman54ls73dfcnh7nkgljddh2x2xkcm0la9mcfnzff8ptm55",
        "outpoint": {"transactionId": "b1" * 32, "index": 0},
        "utxoEntry": {
            "amount": 692_357_211_000,
            "scriptPublicKey": {
                "version": 0,
                "script": "20ae10faeccb80e4777d9d2bf87a2d4e277f4ec8fc9adba8ca35b1b7ffa5de1331ac",
            },
            "blockDaaScore": 1,
            "isCoinbase": False,
        },
    }
    spk = kaspa.ScriptPublicKey(0, coin["utxoEntry"]["scriptPublicKey"]["script"])
    outs = [(spk, 20_000_000), (spk, 691_000_000_000)]  # small output: big storage mass
    low = cc._tx([cc._input(coin, budget=0)], outs, 0)
    high = cc._tx([cc._input(coin, budget=60)], outs, 0)
    assert cc._mass(low) > cc.relay_mass(
        low
    )  # storage mass dominates the SDK mass, not the relay mass
    assert (
        cc.relay_mass(high) == cc.relay_mass(low) + 6_000
    )  # 100 grams per compute-budget unit


def test_clamp_feerate_bounds_floor_and_standard_mass_limit() -> None:
    from kasgate_client.channel_chain import clamp_feerate

    relay = 8_086  # relay mass of the real close
    assert clamp_feerate(100, 51_375, 60, 2_000_000, relay=relay) == 34  # cap bound
    assert clamp_feerate(20, 51_375, 60, 2_000_000, relay=relay) == 20  # in range: kept
    # 100 * (8_086 + 200) / 57_575 = 14.4 -> a low estimate is raised to 15, never lower
    assert clamp_feerate(1, 51_375, 60, 2_000_000, relay=relay) == 15
    assert clamp_feerate(0, 51_375, 60, 2_000_000, relay=relay) == 15
    with pytest.raises(ChannelTransactionError, match="fee cap"):
        clamp_feerate(1, 51_375, 60, 800_000, relay=relay)  # relay floor 828_600 > cap
    with pytest.raises(ChannelTransactionError, match="fee cap"):
        clamp_feerate(1, 51_375, 60, 57_574, relay=1)  # not even 1 sompi/gram fits
    with pytest.raises(ChannelTransactionError, match="standard relay limit"):
        clamp_feerate(1, 100_001, 60, 10**9, relay=1)
