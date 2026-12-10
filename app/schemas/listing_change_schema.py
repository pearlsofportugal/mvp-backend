"""Schemas for the listing change history."""
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field


class ListingChangeRead(BaseModel):
    """One thing a scrape did to one listing, with enough of the listing to recognise it."""

    id: UUID
    listing_id: UUID
    scrape_job_id: UUID | None = None
    source_partner: str | None = None
    change_type: Literal["new", "changed", "reactivated", "removed"]
    changes: dict[str, Any] | None = Field(
        None,
        description=(
            'For "changed"/"reactivated": field -> {"old", "new"} ({} for long text; '
            '"media" -> {"added", "removed"}). For "removed": {"reason": '
            '"missing" | "gone" | "sold" | "url_changed"}.'
        ),
    )
    created_at: datetime

    # The listing as it is now
    title: str | None = None
    source_url: str | None = None
    price_amount: float | None = None
    price_currency: str | None = None
