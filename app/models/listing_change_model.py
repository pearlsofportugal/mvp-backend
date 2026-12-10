"""ListingChange SQLAlchemy model — what each scrape did to each listing."""
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

CHANGE_NEW = "new"
CHANGE_CHANGED = "changed"
CHANGE_REACTIVATED = "reactivated"
CHANGE_REMOVED = "removed"
CHANGE_TYPES = (CHANGE_NEW, CHANGE_CHANGED, CHANGE_REACTIVATED, CHANGE_REMOVED)

# Why a listing was removed (stored as changes["reason"])
REASON_MISSING = "missing"          # no longer listed on the site
REASON_GONE = "gone"                # its page answers 404/410
REASON_SOLD = "sold"                # the page says sold/rented
REASON_URL_CHANGED = "url_changed"  # same property, new address


class ListingChange(Base):
    """One event in a listing's life. Unchanged visits are not recorded."""

    __tablename__ = "listing_changes"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    listing_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("listings.id", ondelete="CASCADE"), index=True
    )
    # Not a foreign key: the history outlives a deleted job.
    scrape_job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    source_partner: Mapped[str | None] = mapped_column(String(50), index=True)
    change_type: Mapped[str] = mapped_column(String(12))
    changes: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"),
        comment='changed: {"price_amount": {"old": ..., "new": ...}}; removed: {"reason": "sold"}',
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True
    )

    def __repr__(self) -> str:
        return f"<ListingChange(listing={self.listing_id}, type={self.change_type})>"
