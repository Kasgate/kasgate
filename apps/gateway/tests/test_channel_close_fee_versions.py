"""Channel close fee 1.0 % (100 bps) for new channels; channels opened on the earlier 1.5 % covenant keep 150 bps.

New opens compile channel.sil (1.0 %, 0.2 KAS floor). A channel already recorded on the pinned 1.5 % covenant
(channel_v1_150bps.sil) is recognised from its stored script public key, with no migration, and keeps reporting,
checking vouchers and closing at 1.5 %.
"""

import hashlib

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.channels import covenant, recorded_channel_close_fee_bps
from app.channels.covenant import (
    LEGACY_SOURCE_SHA256,
    SOURCE_SHA256,
    detect_channel_close_fee_bps,
    p2sh_script_public_key,
    redeem_script,
)
from app.channels.errors import VoucherRejected
from app.channels.opening import expected_script_public_key
from app.channels.params import channel_params
from app.channels.payment import ChannelSnapshot, VoucherIn, check_voucher
from app.channels.status import check_close_outputs, close_figures
from app.channels.voucher import (
    CLOSE_FEE_BPS,
    LEGACY_CLOSE_FEE_BPS,
    MIN_OUTPUT_SOMPI,
    ChannelNetwork,
    ChannelParams,
    ChannelState,
    Voucher,
    VoucherError,
    VoucherVerifier,
    close_fee,
    close_fee_for_bps,
)
from app.config import get_settings
from app.models import ChannelStatus
from app.statement import channel_statement_amounts
from tests.conftest import PRICE_SOMPI, Seed, StubEngine, bearer
from tests.test_channel_gateway import (
    BUYER,
    COVENANT,
    MERCHANT_PK,
    TIMEOUT_DAA,
    insert_channel,
    voucher_header,
)
from tests.test_channel_gateway import channels_on as channels_on

__all__ = ["channels_on"]

LEGACY_SHA = "16b3e70a9c9d333072dde4df5d32bf858c8fd5291ffac8ce7a9ac6689c73b221"
MAX_MINER_FEE = covenant.MAX_MINER_FEE_SOMPI


def recorded_spk(bps: int) -> str:
    """The P2SH script public key the gateway would have recorded for BUYER / MERCHANT_PK on the covenant of §bps§."""
    settings = get_settings()
    redeem = redeem_script(
        bytes.fromhex(BUYER),
        bytes.fromhex(MERCHANT_PK),
        settings.kasgate_treasury_address,
        TIMEOUT_DAA,
        covenant.NETWORK_BYTE,
        bps,
    )
    return p2sh_script_public_key(redeem).hex()


# ---------------------------------------------------------------- pure rules


def test_fee_rates_and_pins() -> None:
    assert CLOSE_FEE_BPS == 100 and LEGACY_CLOSE_FEE_BPS == 150
    assert LEGACY_SOURCE_SHA256 == LEGACY_SHA != SOURCE_SHA256
    assert hashlib.sha256(covenant.LEGACY_SOURCE_PATH.read_bytes()).hexdigest() == LEGACY_SHA
    assert "int pct = (settled * 10 + 999) / 1000;" in covenant.SOURCE
    assert "int pct = (settled * 15 + 999) / 1000;" in covenant.LEGACY_SOURCE
    assert "int constant FEE_FLOOR = 20000000;" in covenant.SOURCE
    assert "int constant FEE_FLOOR = 20000000;" in covenant.LEGACY_SOURCE
    for settled in (1, 40_000_000, 1_999_999_999, 2_000_000_001, 10**12, 10**17):
        assert close_fee(settled) == close_fee_for_bps(settled, 100) == max(-(-settled // 100), 20_000_000)
        assert close_fee(settled, 150) == max(-(-settled * 15 // 1000), 20_000_000)
    with pytest.raises(VoucherError) as err:
        close_fee_for_bps(10**12, 125)
    assert err.value.code == "bad_fee_rate"


def test_new_and_legacy_scripts_differ_and_are_told_apart_by_spk() -> None:
    settings = get_settings()
    new, legacy = recorded_spk(100), recorded_spk(150)
    assert new != legacy
    args = (bytes.fromhex(BUYER), bytes.fromhex(MERCHANT_PK), settings.kasgate_treasury_address, TIMEOUT_DAA)
    assert detect_channel_close_fee_bps(new, *args) == 100
    assert detect_channel_close_fee_bps(legacy, *args) == 150
    assert detect_channel_close_fee_bps("00", *args) is None
    common = {"buyer_pubkey": BUYER, "merchant_pubkey": MERCHANT_PK, "timeout_daa": TIMEOUT_DAA}
    assert recorded_channel_close_fee_bps(settings, script_public_key=legacy, **common) == 150
    assert recorded_channel_close_fee_bps(settings, script_public_key=new, **common) == 100
    # unknown script (e.g. treasury changed since the open): the current rate, never an exception
    assert recorded_channel_close_fee_bps(settings, script_public_key="00", **common) == 100


def test_new_opens_compile_only_the_1_percent_covenant() -> None:
    settings = get_settings().model_copy(update={"channels_enabled": True})
    params = channel_params(_Endpoint(), "", settings, merchant_pubkey=MERCHANT_PK)
    assert params.source_sha256 == SOURCE_SHA256
    spk = expected_script_public_key(params, bytes.fromhex(BUYER)).hex()
    assert spk == recorded_spk(100) != recorded_spk(150)


class _Endpoint:
    slug = "weather"
    price_sompi = PRICE_SOMPI
    channel_price_sompi = None


def test_voucher_capacity_reserve_and_close_split_follow_the_channel_rate() -> None:
    settled = 3_000_000_000  # 30 KAS: 1.0 % = 0.3 KAS, 1.5 % = 0.45 KAS
    exact_150 = settled + close_fee(settled, 150) + MIN_OUTPUT_SOMPI + MAX_MINER_FEE

    def snapshot(bps: int, capacity: int) -> ChannelSnapshot:
        return ChannelSnapshot(
            covenant_id=COVENANT,
            buyer_pubkey=BUYER,
            capacity_sompi=capacity,
            open_daa=1_000_000,
            timeout_daa=TIMEOUT_DAA,
            last_sequence=0,
            last_settled_sompi=0,
            status="open",
            close_fee_bps=bps,
        )

    voucher = VoucherIn(covenant_id=COVENANT, sequence=1, settled_sompi=settled, sig="00" * 64)
    # the capacity rule runs before the signature check: bad_signature means the reserve passed
    for bps, capacity, reason in (
        (150, exact_150, "bad_signature"),
        (150, exact_150 - 1, "over_capacity"),
        (100, exact_150 - 1, "bad_signature"),  # the same capacity is enough at 1.0 %
    ):
        with pytest.raises(VoucherRejected) as err:
            check_voucher(snapshot(bps, capacity), voucher, settled, 1_000_000)
        assert err.value.code == reason, (bps, capacity)
    legacy = close_figures(settled, 150)
    assert (legacy.treasury_output_sompi, legacy.merchant_output_sompi) == (45_000_000, 2_955_000_000)
    new = close_figures(settled)
    assert (new.treasury_output_sompi, new.merchant_output_sompi) == (30_000_000, 2_970_000_000)
    assert check_close_outputs(settled, 2_955_000_000, 45_000_000, 150) == legacy
    with pytest.raises(VoucherError):
        check_close_outputs(settled, 2_970_000_000, 30_000_000, 150)


def test_voucher_verifier_uses_the_channel_rate() -> None:
    params = ChannelParams(
        network=ChannelNetwork.TESTNET_10,
        covenant_id="11" * 32,
        buyer_pubkey=BUYER,
        capacity_sompi=10**12,
        price_sompi=1,
    )
    assert params.close_fee_bps == 100
    legacy = ChannelParams.model_validate({**params.model_dump(), "close_fee_bps": 150})
    assert legacy.close_fee_bps == 150
    with pytest.raises(ValueError):
        ChannelParams.model_validate({**params.model_dump(), "close_fee_bps": 125})
    voucher = Voucher(sequence=1, settled_sompi=10**9, signature=bytes(64))
    with pytest.raises(VoucherError) as err:  # fee checks pass, so the signature check is what fails
        VoucherVerifier().verify(legacy, ChannelState(), voucher)
    assert err.value.code == "bad_signature"


def test_statement_amounts_use_the_channel_rate() -> None:
    settled = 3_000_000_000
    assert channel_statement_amounts(ChannelStatus.CLOSED, settled) == (settled, 30_000_000, 2_970_000_000)
    assert channel_statement_amounts(ChannelStatus.CLOSED, settled, 150) == (settled, 45_000_000, 2_955_000_000)


# ---------------------------------------------------------------- HTTP


async def test_params_advertise_100_bps_for_new_opens(
    client: httpx.AsyncClient, seeded: Seed, channels_on: None
) -> None:
    response = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert response.status_code == 200
    assert response.headers["X-KasGate-Channel-Close-Fee-Bps"] == "100"
    assert response.headers["X-KasGate-Channel-Close-Fee-Floor-Sompi"] == "20000000"
    assert response.json()["source_sha256"] == SOURCE_SHA256


async def test_legacy_channel_reports_150_and_new_channel_reports_100(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
    stub_engine: StubEngine,
) -> None:
    legacy_id = hashlib.sha256(b"legacy-150").hexdigest()
    new_id = hashlib.sha256(b"new-100").hexdigest()
    settled = 3 * PRICE_SOMPI  # 60 KAS: 1.0 % = 0.6 KAS, 1.5 % = 0.9 KAS
    for cid, bps in ((legacy_id, 150), (new_id, 100)):
        await insert_channel(
            sessionmaker,
            seeded,
            covenant=cid,
            last_sequence=3,
            last_settled=settled,
            script_public_key=recorded_spk(bps),
        )
    listed = await client.get("/v1/merchant/channels", headers=bearer(seeded.api_key))
    assert listed.status_code == 200
    items = {item["channel_id"]: item for item in listed.json()}
    assert items[legacy_id]["close_fee_bps"] == 150
    assert items[legacy_id]["close_fee_sompi"] == 90_000_000
    assert items[legacy_id]["closable"] is True
    assert items[new_id]["close_fee_bps"] == 100
    assert items[new_id]["close_fee_sompi"] == 60_000_000


async def test_legacy_channel_voucher_reserve_is_checked_at_150_bps(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,
) -> None:
    settled = PRICE_SOMPI  # 20 KAS: 1.0 % = 0.2 KAS (floor), 1.5 % = 0.3 KAS
    exact_150 = settled + close_fee(settled, 150) + MIN_OUTPUT_SOMPI + MAX_MINER_FEE
    short = hashlib.sha256(b"legacy-short").hexdigest()
    await insert_channel(
        sessionmaker, seeded, covenant=short, capacity=exact_150 - 1, script_public_key=recorded_spk(150)
    )
    rejected = await client.get("/p/weather", headers=voucher_header(1, settled, covenant=short))
    assert rejected.json()["reason"] == "over_capacity"  # would pass at 1.0 %, not at the channel's 1.5 %
    exact = hashlib.sha256(b"legacy-exact").hexdigest()
    await insert_channel(sessionmaker, seeded, covenant=exact, capacity=exact_150, script_public_key=recorded_spk(150))
    ok = await client.get("/p/weather", headers=voucher_header(1, settled, covenant=exact))
    assert ok.status_code == 200, ok.text
