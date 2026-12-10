"""ScrapeJob SQLAlchemy model — tracks scraping job status and progress."""
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import DateTime, Integer, JSON, String, Text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

_MAX_LOG_ENTRIES = 500
_MAX_URL_ENTRIES = 2000
_LEVEL_TO_BUCKET = {"error": "errors", "warning": "warnings", "info": "info"}


class ScrapeJob(Base):
    __tablename__ = "scrape_jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    site_key: Mapped[str] = mapped_column(String(50), index=True, comment="pearls")
    base_url: Mapped[str | None] = mapped_column(String(2048))
    start_url: Mapped[str] = mapped_column(String(2048))
    max_pages: Mapped[int] = mapped_column(Integer, default=10)
    
    # Status tracking
    status: Mapped[str] = mapped_column(
        String(20),
        default="pending",
        index=True,
        comment="pending, running, completed, failed, cancelled",
    )
    progress: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"),
        default=dict,
        comment='{"pages_visited": 0, "listings_found": 0, "listings_scraped": 0, "errors": 0}',
    )
    config: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"),
        comment="Runtime config: min_delay, max_delay, user_agent, etc.",
    )
    logs: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"),
        default=dict,
        comment='{"errors": [], "warnings": [], "info": []}',
    )
    urls: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"),
        default=dict,
        comment='{"found": [], "scraped": [], "failed": []}',
    )
    error_message: Mapped[str | None] = mapped_column(Text)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True)
    execution_id: Mapped[str | None] = mapped_column(String(512))
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    dispatch_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Timestamps
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def __repr__(self) -> str:
        return f"<ScrapeJob(id={self.id}, site={self.site_key}, status={self.status})>"

    def mark_running(self) -> None:
        now = datetime.now(timezone.utc)
        self.status = "running"
        self.started_at = now
        self.completed_at = None
        self.error_message = None
        self.cancel_requested_at = None
        self.last_heartbeat_at = now
        self.attempt_count += 1
        self.progress = {
            "pages_visited": 0,
            "listings_found": 0,
            "listings_scraped": 0,
            "errors": 0,
            "warnings": 0,
            "new_listings": 0,
            "updated_listings": 0,  # every already-stored listing visited, changed or not
            "changed_listings": 0,
            "unchanged_listings": 0,
            "reactivated_listings": 0,
            "removed_listings": 0,
            "skipped_sold": 0,
            "removal_blocked": False,  # a safety limit stopped the automatic removal
        }
        self.logs = {
            "errors": [],
            "warnings": [],
            "info": [],
        }
        self.urls = {
            "found": [],
            "scraped": [],
            "failed": [],
        }

    def mark_completed(self) -> None:
        self.last_heartbeat_at = datetime.now(timezone.utc)
        self.status = "completed"
        self.completed_at = datetime.now(timezone.utc)

    def mark_failed(self, error: str) -> None:
        self.last_heartbeat_at = datetime.now(timezone.utc)
        self.status = "failed"
        self.completed_at = datetime.now(timezone.utc)
        self.error_message = error

    def mark_cancelled(self) -> None:
        self.last_heartbeat_at = datetime.now(timezone.utc)
        self.status = "cancelled"
        self.completed_at = datetime.now(timezone.utc)

    def request_cancel(self) -> None:
        if self.status == "pending":
            self.mark_cancelled()
            return
        self.cancel_requested_at = datetime.now(timezone.utc)

    def touch_heartbeat(self) -> None:
        self.last_heartbeat_at = datetime.now(timezone.utc)

    def update_progress(self, **kwargs: Any) -> None:
        """Update progress counters. E.g. update_progress(pages_visited=3, listings_scraped=15)."""
        if self.progress is None:
            self.progress = {}
        updated = {**self.progress, **kwargs}
        self.progress = updated

    def add_log(self, level: str, message: str, url: str | None = None) -> None:
        """Add a log entry. Level: 'error', 'warning', 'info'."""
        if self.logs is None:
            self.logs = {"errors": [], "warnings": [], "info": []}
    
        bucket_key = _LEVEL_TO_BUCKET.get(level, f"{level}s")  # fallback seguro
        current = dict(self.logs)
        bucket = list(current.get(bucket_key, []))
        if len(bucket) >= _MAX_LOG_ENTRIES:
            return
    
        log_entry: dict = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "message": message,
        }
        if url:
            log_entry["url"] = url
    
        bucket.append(log_entry)
        current[bucket_key] = bucket
        self.logs = current

    def add_url(self, status: str, url: str) -> None:
        """Track URLs. Status: 'found', 'scraped', 'failed'."""
        if self.urls is None:
            self.urls = {"found": [], "scraped": [], "failed": []}

        current = dict(self.urls)
        bucket = list(current.get(status, []))
        if len(bucket) >= _MAX_URL_ENTRIES:
            return
        if url not in bucket:
            bucket.append(url)
        current[status] = bucket
        self.urls = current
