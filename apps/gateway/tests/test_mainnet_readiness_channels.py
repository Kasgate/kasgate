"""Mainnet Beta channel capacity cap and the explicit on-chain channel close fee (150 bps, pinned covenant)."""

import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.channel_gateway as channel_gateway
from app.channels import VerifiedOpen
from app.channels.voucher import CLOSE_FEE_BPS, close_fee
from app.config import Settings, get_settings
from tests.channel_open_support import signed
from tests.conftest import Seed, SettingsOverride
from tests.test_channel_gateway import BUYER, BUYER_SECRET, MERCHANT_PK, OPEN_DAA
from tests.test_channel_gateway import channels_on as channels_on

CAP = 500_000_000_000  # 5,000 KAS


def open_body(capacity: int, tag: str) -> dict[str, Any]:
    return signed(
        {
            "slug": "weather",
            "funding_txid": hashlib.sha256(tag.encode()).hexdigest(),
            "output_index": 0,
            "buyer_pubkey": BUYER,
            "capacity_sompi": capacity,
        },
        BUYER_SECRET,
    )


@pytest.fixture
def verify_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    async def fake_verify_open(node: Any, lookup: Any, params: Any, body: Any) -> VerifiedOpen:
        calls.append(body.capacity_sompi)
        return VerifiedOpen(
            covenant_id=hashlib.sha256(body.funding_txid.encode()).hexdigest(),
            open_daa=OPEN_DAA,
            capacity_sompi=body.capacity_sompi,
            script_public_key="0000aa20" + "11" * 32 + "87",
            merchant_pubkey=MERCHANT_PK,
        )

    monkeypatch.setattr(channel_gateway, "verify_open", fake_verify_open)
    return calls


async def channel_count(maker: async_sessionmaker[AsyncSession]) -> int:
    from app.models import Channel

    async with maker() as session:
        return int((await session.execute(select(func.count()).select_from(Channel))).scalar_one())


def test_default_cap_is_5000_kas() -> None:
    assert Settings.model_fields["channel_beta_max_capacity_sompi"].default == CAP


def test_negative_cap_is_refused(override_settings: SettingsOverride) -> None:
    override_settings(channel_beta_max_capacity_sompi="-1")
    with pytest.raises(ValidationError):
        get_settings()


async def test_capacity_at_cap_passes(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,
    verify_calls: list[int],  # noqa: F811
) -> None:
    response = await client.post("/v1/channels", json=open_body(CAP, "at-cap"))
    assert response.status_code == 201, response.text
    assert verify_calls == [CAP]


async def test_capacity_one_sompi_over_cap_is_rejected_before_chain_lookup(
    client: httpx.AsyncClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    seeded: Seed,
    channels_on: None,  # noqa: F811
    verify_calls: list[int],
) -> None:
    before = await channel_count(sessionmaker)
    response = await client.post("/v1/channels", json=open_body(CAP + 1, "over-cap"))
    assert response.status_code == 400, response.text
    assert response.json()["error"] == "channel_capacity_exceeds_beta_cap"
    assert str(CAP) in response.json()["message"]
    assert verify_calls == []
    assert await channel_count(sessionmaker) == before


async def test_cap_zero_disables_the_cap(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,  # noqa: F811
    verify_calls: list[int],
    override_settings: SettingsOverride,
) -> None:
    override_settings(channel_beta_max_capacity_sompi="0")
    response = await client.post("/v1/channels", json=open_body(CAP * 10, "cap-disabled"))
    assert response.status_code == 201, response.text


async def test_configured_cap_is_honoured(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,  # noqa: F811
    verify_calls: list[int],
    override_settings: SettingsOverride,
) -> None:
    override_settings(channel_beta_max_capacity_sompi=str(1_000_000_000_000))
    assert (await client.post("/v1/channels", json=open_body(CAP + 1, "raised-cap"))).status_code == 201


BODY_KEYS = {
    "network",
    "merchant_pubkey",
    "treasury_address",
    "timeout_daa",
    "min_capacity_sompi",
    "max_miner_fee_sompi",
    "price_sompi",
    "source_sha256",
    "compiler_version",
    "voucher_tag",
}


async def test_params_show_cap_and_close_fee_up_front_in_headers(
    client: httpx.AsyncClient,
    seeded: Seed,
    channels_on: None,
    override_settings: SettingsOverride,
) -> None:
    from app.channels.params import ChannelParamsOut

    response = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert response.status_code == 200
    assert set(response.json()) == BODY_KEYS  # strict ChannelParamsOut body: no extra keys
    ChannelParamsOut.model_validate(response.json())
    assert response.headers["X-KasGate-Channel-Close-Fee-Bps"] == "100"
    assert response.headers["X-KasGate-Channel-Close-Fee-Floor-Sompi"] == "20000000"
    assert response.headers["X-KasGate-Channel-Max-Capacity-Sompi"] == str(CAP)
    override_settings(channel_beta_max_capacity_sompi="0")
    response = await client.get("/v1/channels/params", params={"slug": "weather"})
    assert set(response.json()) == BODY_KEYS
    assert response.headers["X-KasGate-Channel-Max-Capacity-Sompi"] == "0"  # 0 = cap disabled


def test_openapi_documents_channel_limit_headers_in_both_copies() -> None:
    import yaml

    root = Path(__file__).resolve().parents[3]
    copies = [
        root / "docs" / "openapi" / "kasgate-402.v1.yaml",
        root / "apps" / "gateway" / "app" / "static" / "kasgate-402.v1.yaml",
    ]
    texts = [c.read_text() for c in copies]
    assert texts[0] == texts[1]
    for text in texts:
        spec = yaml.safe_load(text)
        headers = spec["paths"]["/v1/channels/params"]["get"]["responses"]["200"]["headers"]
        assert set(headers) >= {
            "X-KasGate-Channel-Close-Fee-Bps",
            "X-KasGate-Channel-Close-Fee-Floor-Sompi",
            "X-KasGate-Channel-Max-Capacity-Sompi",
        }
        schemas = spec["components"]["schemas"]
        assert schemas["ChannelParams"].get("additionalProperties") is False
        assert "close_fee_bps" not in schemas["ChannelParams"]["properties"]
        assert "close_fee_bps" in schemas["ChannelRead"]["properties"]
        assert "close_fee_bps" in schemas["ChannelRead"]["required"]


def test_close_fee_is_100_bps_with_floor_as_pinned_in_the_covenant() -> None:
    assert CLOSE_FEE_BPS == 100
    assert close_fee(100 * 100_000_000) == 100_000_000  # 1.0 % of 100 KAS (the GateKeeper rate)
    assert close_fee(1_000_000_000) == 20_000_000  # 0.2 KAS floor below 20 KAS settled
    assert close_fee(100 * 100_000_000, 150) == 150_000_000  # a channel opened on the earlier 1.5 % covenant
