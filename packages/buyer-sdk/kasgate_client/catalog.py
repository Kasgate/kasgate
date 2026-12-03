"""Public catalog models returned by GET /v1/catalog and GET /.well-known/x402."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

from .constants import X402_SCHEME


class Reputation(BaseModel):
    """kasgate-reputation-v1 on a catalog, endpoint, directory or seller object.

    `score` is an integer 0-100, or null when the seller is new (below the
    distinct-payer / counted-call floor).
    """

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    score: int | None = Field(default=None, ge=0, le=100)
    success_rate: float | None = Field(default=None, ge=0, le=1)
    paid_calls_30d: int = Field(ge=0)
    distinct_payers_30d: int = Field(ge=0)
    tenure_days: int = Field(ge=0)
    updated_at: str

    @field_validator("success_rate", mode="before")
    @classmethod
    def _fraction(cls, value: object) -> object:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int):
            return float(value)
        return value

    @field_validator("updated_at")
    @classmethod
    def _rfc3339(cls, value: str) -> str:
        raw = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            datetime.fromisoformat(raw)
        except ValueError as exc:
            raise ValueError("updated_at must be an RFC 3339 timestamp") from exc
        return value


class SellerInfo(BaseModel):
    """Seller object on a catalog or directory entry; `reputation` here is seller-level."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)

    display_name: str
    reputation: Reputation


class CatalogEndpoint(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    slug: str
    name: str
    description: str | None = None
    category: str | None = None
    agent_roles: list[str] = Field(default_factory=list)
    methods: list[str]
    price_currency: str = "KAS"
    price_sompi: int | None = Field(default=None, gt=0)
    price_kas: str | None = None
    price_usd_micros: int | None = Field(default=None, gt=0)
    price_usd: str | None = None
    network: str
    schemes: list[str]
    paid_url: str
    input_schema: dict[str, Any] | None = None
    reputation: Reputation | None = None
    seller: SellerInfo | None = None

    def is_within_max_price(self, max_price_sompi: int) -> bool:
        # USD listings have no locked sompi price until quote/402 time, so they are not payable from the catalog alone.
        return self.price_sompi is not None and self.price_sompi <= max_price_sompi


def score_meets_min(score: int | None, min_score: int | None) -> bool:
    """Whether a reputation score should be kept for `min_score`.

    When `min_score` is set, null (new seller) scores are excluded. A score equal
    to the threshold is included.
    """
    if min_score is None:
        return True
    return score is not None and score >= min_score


def filter_items_by_min_score(
    items: list[CatalogEndpoint], min_score: int | None
) -> list[CatalogEndpoint]:
    """Drop items whose reputation score is null or below `min_score` (no-op if unset)."""
    if min_score is None:
        return list(items)
    return [
        item
        for item in items
        if score_meets_min(
            None if item.reputation is None else item.reputation.score, min_score
        )
    ]


class CatalogPage(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    catalog_version: Literal[1] = 1
    x402_version: Literal[2] = 2
    scheme: Literal["kaspa-exact-v1"] = X402_SCHEME  # type: ignore[assignment]
    asset: Literal["KAS"] = "KAS"
    network: str
    gateway_base_url: str
    items: list[CatalogEndpoint]
    next_cursor: str | None = None
    limit: int = Field(ge=1)


class DiscoverResult(BaseModel):
    """A catalog page plus the client's max_price_sompi circuit breaker.

    Discovery never pays. Endpoints priced above the cap stay in `items`; `payable` lists only
    those the client would be willing to sign for.
    """

    model_config = ConfigDict(extra="forbid")

    catalog: CatalogPage
    max_price_sompi: int = Field(gt=0)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def items(self) -> list[CatalogEndpoint]:
        return self.catalog.items

    @computed_field  # type: ignore[prop-decorator]
    @property
    def next_cursor(self) -> str | None:
        return self.catalog.next_cursor

    @computed_field  # type: ignore[prop-decorator]
    @property
    def payable(self) -> list[CatalogEndpoint]:
        return [
            item
            for item in self.catalog.items
            if item.is_within_max_price(self.max_price_sompi)
        ]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def exceeding_max_price(self) -> list[CatalogEndpoint]:
        return [
            item
            for item in self.catalog.items
            if not item.is_within_max_price(self.max_price_sompi)
        ]
