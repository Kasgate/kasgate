"""Agent listing metadata, validation and storage helpers."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import ColumnElement, and_, or_

if TYPE_CHECKING:
    from app.models import Endpoint

ListingType = Literal["api", "agent"]
ConnectionType = Literal["rest", "webhook", "mcp", "a2a"]
Visibility = Literal["public", "private"]
AgentCategory = Literal[
    "data",
    "ai",
    "finance",
    "weather",
    "geo",
    "media",
    "search",
    "dev-tools",
    "other",
    "kaspa",
    "market-data",
    "web-tools",
    "network-security",
    "utilities",
]
AGENT_DEFAULT_PRICE_SOMPI: Final = 60_000_000
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _text(value: str | None) -> str | None:
    if value is not None and _CONTROL.search(value):
        raise ValueError("text must not contain control characters")
    return value


def _logo(value: str | None) -> str | None:
    if value is None:
        return None
    from app.merchant_showcase import validate_public_https_url

    return validate_public_https_url(value.strip(), "logo_url")


class AgentDetails(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=120)
    framework: str | None = Field(default=None, max_length=60)
    category: AgentCategory | None = None
    connection_type: ConnectionType
    logo_url: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=500)

    _clean_text = field_validator("name", "framework", "description")(_text)
    _clean_logo = field_validator("logo_url")(_logo)


class AgentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=120)
    framework: str | None = Field(default=None, max_length=60)
    category: AgentCategory | None = None
    connection_type: ConnectionType | None = None
    logo_url: str | None = Field(default=None, max_length=500)
    description: str | None = Field(default=None, max_length=500)

    _clean_text = field_validator("name", "framework", "description")(_text)
    _clean_logo = field_validator("logo_url")(_logo)


class AgentRead(BaseModel):
    """Stored agent metadata; top level edits to shared columns are reflected here."""

    name: str
    framework: str | None = None
    category: str | None = None
    connection_type: ConnectionType
    logo_url: str | None = None
    description: str | None = None


def stored_agent(agent: AgentDetails) -> dict[str, Any]:
    return {
        "framework": agent.framework,
        "connection_type": agent.connection_type,
        "logo_url": agent.logo_url,
    }


def agent_data(endpoint: Any) -> dict[str, Any] | None:
    if getattr(endpoint, "listing_type", "api") != "agent":
        return None
    details = endpoint.agent_details or {}
    return {
        "name": endpoint.name,
        "framework": details.get("framework"),
        "category": endpoint.category,
        "connection_type": details.get("connection_type"),
        "logo_url": details.get("logo_url"),
        "description": endpoint.description,
    }


def visibility_data(endpoint: Any) -> Visibility | None:
    if getattr(endpoint, "listing_type", "api") != "agent":
        return None
    return "public" if endpoint.is_public_listed else "private"


def public_agent_fields(endpoint: Endpoint) -> dict[str, Any]:
    kind = getattr(endpoint, "listing_type", None) or "api"
    if kind != "agent":
        return {"listing_type": "api"}
    return {
        "listing_type": "agent",
        "agent": AgentRead.model_validate(agent_data(endpoint)),
        "visibility": visibility_data(endpoint),
        "chargeable": bool(endpoint.upstream_url) and bool(endpoint.is_active),
    }


def buyer_visible_listing() -> ColumnElement[bool]:
    """Hide private agents and agent profiles that have no callable upstream from buyer routes."""
    from app.models import Endpoint

    return or_(
        Endpoint.listing_type != "agent",
        and_(
            Endpoint.is_public_listed.is_(True),
            Endpoint.is_active.is_(True),
            Endpoint.upstream_url != "",
        ),
    )


def apply_agent_update(endpoint: Endpoint, changes: dict[str, Any]) -> None:
    from fastapi import HTTPException

    requested_type = changes.pop("listing_type", endpoint.listing_type)
    if requested_type != endpoint.listing_type:
        raise HTTPException(status_code=422, detail="listing_type cannot be changed after creation")
    has_agent = "agent" in changes
    has_visibility = "visibility" in changes
    if endpoint.listing_type != "agent":
        if has_agent or has_visibility:
            raise HTTPException(status_code=422, detail="agent and visibility apply to agent listings only")
        return

    if has_visibility:
        visibility = changes.pop("visibility")
        public = visibility == "public"
        if "is_public_listed" in changes and changes["is_public_listed"] != public:
            raise HTTPException(status_code=422, detail="visibility and is_public_listed conflict")
        changes["is_public_listed"] = public

    patch: dict[str, Any] = {}
    if has_agent:
        patch = dict(changes.pop("agent"))
        invalid = [key for key in ("name", "connection_type") if key in patch and patch[key] is None]
        if invalid:
            raise HTTPException(status_code=422, detail=f"agent fields cannot be null: {', '.join(invalid)}")

    current = agent_data(endpoint) or {}
    merged = dict(current)
    for key in ("name", "description", "category"):
        if key in changes:
            if key in patch and patch[key] != changes[key]:
                raise HTTPException(status_code=422, detail=f"{key} and agent.{key} conflict")
            merged[key] = changes[key]
    merged.update(patch)
    from pydantic import ValidationError

    try:
        validated = AgentDetails.model_validate(merged)
    except ValidationError as exc:
        error = exc.errors(include_url=False, include_context=False, include_input=False)[0]
        location = ".".join(str(part) for part in error["loc"])
        raise HTTPException(status_code=422, detail=f"agent.{location}: {error['msg']}") from exc
    changes["name"] = validated.name
    changes["description"] = validated.description
    changes["category"] = validated.category
    endpoint.agent_details = stored_agent(validated)


async def hidden_agent_slugs(session: Any, slugs: set[str]) -> set[str]:
    """Agent slugs in a cached public response that are no longer publicly visible."""
    if not slugs:
        return set()
    from sqlalchemy import select

    from app.models import Endpoint, Merchant

    rows = await session.execute(
        select(Endpoint.slug)
        .join(Merchant, Merchant.id == Endpoint.merchant_id)
        .where(
            Endpoint.slug.in_(slugs),
            Endpoint.listing_type == "agent",
            Endpoint.is_public_listed.is_(True),
            Endpoint.is_active.is_(True),
            Merchant.is_active.is_(True),
        )
    )
    return slugs - set(rows.scalars())
