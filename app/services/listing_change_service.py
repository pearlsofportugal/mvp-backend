"""Reading the listing change history (it is written where the changes happen)."""
import math
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.listing_change_model import ListingChange
from app.models.listing_model import Listing
from app.schemas.base_schema import Meta
from app.schemas.listing_change_schema import ListingChangeRead


async def list_changes(
    db: AsyncSession,
    *,
    since: datetime | None = None,
    scrape_job_id: UUID | None = None,
    listing_id: UUID | None = None,
    source_partner: str | None = None,
    change_type: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[ListingChangeRead], Meta]:
    """Newest first."""
    conditions = []
    if since is not None:
        conditions.append(ListingChange.created_at > since)
    if scrape_job_id is not None:
        conditions.append(ListingChange.scrape_job_id == scrape_job_id)
    if listing_id is not None:
        conditions.append(ListingChange.listing_id == listing_id)
    if source_partner:
        conditions.append(ListingChange.source_partner == source_partner)
    if change_type:
        conditions.append(ListingChange.change_type == change_type)

    total = await db.scalar(select(func.count(ListingChange.id)).where(*conditions)) or 0
    rows = (
        await db.execute(
            select(
                ListingChange,
                Listing.title,
                Listing.source_url,
                Listing.price_amount,
                Listing.price_currency,
            )
            .join(Listing, Listing.id == ListingChange.listing_id)
            .where(*conditions)
            .order_by(ListingChange.created_at.desc(), ListingChange.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()

    items = [
        ListingChangeRead(
            id=change.id,
            listing_id=change.listing_id,
            scrape_job_id=change.scrape_job_id,
            source_partner=change.source_partner,
            change_type=change.change_type,
            changes=change.changes,
            created_at=change.created_at,
            title=title,
            source_url=source_url,
            price_amount=price_amount,
            price_currency=price_currency,
        )
        for change, title, source_url, price_amount, price_currency in rows
    ]
    return items, Meta(page=page, page_size=page_size, total=total, pages=math.ceil(total / page_size))
