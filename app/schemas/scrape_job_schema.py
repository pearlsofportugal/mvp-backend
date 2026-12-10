"""Pydantic schemas for ScrapeJob API requests and responses."""

import ipaddress
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlparse
from uuid import UUID

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.enums import JobStatus  # noqa: F401 — re-exported for API consumers


_SSRF_BLOCKED_HOSTS = frozenset({
    "localhost",
    "metadata.google.internal",
    "127.0.0.1",
    "::1",
    "169.254.169.254",  # GCP / AWS link-local metadata
})


# ---------------------------------------------------------------------------
# Job configuration
# ---------------------------------------------------------------------------

class JobConfig(BaseModel):
    """Runtime configuration for a scrape job."""

    min_delay: float = Field(2.0, ge=0.5, description="Minimum delay between requests (seconds).")
    max_delay: float = Field(5.0, ge=1.0, description="Maximum delay between requests (seconds).")
    user_agent: str | None = Field(
        None,
        description="Custom User-Agent string. Should include bot name and a contact URL or email.",
    )

    @model_validator(mode="after")
    def max_delay_must_exceed_min(self) -> "JobConfig":
        if self.max_delay < self.min_delay:
            raise ValueError("max_delay must be greater than or equal to min_delay.")
        return self


# ---------------------------------------------------------------------------
# Create
# ---------------------------------------------------------------------------

class JobCreate(BaseModel):
    """Schema for creating a new scrape job."""

    site_key: str = Field(..., min_length=1, description="Site configuration key (e.g. 'pearls').")
    start_url: str = Field(..., description="URL to begin scraping from.", json_schema_extra={"format": "uri"})
    max_pages: int = Field(10, ge=1, le=500, description="Maximum number of listing pages to scrape.")
    config: JobConfig | None = Field(None, description="Optional runtime configuration overrides.")
    idempotency_key: str | None = Field(
        None, min_length=1, max_length=128,
        description="Optional client key. Retried requests with the same key return the original job.",
    )

    @field_validator("start_url")
    @classmethod
    def validate_start_url(cls, v: str) -> str:
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https"):
            raise ValueError("start_url must use http or https scheme")
        hostname = (parsed.hostname or "").lower()
        if not hostname:
            raise ValueError("start_url must contain a valid hostname")
        if hostname in _SSRF_BLOCKED_HOSTS or hostname.endswith((".internal", ".local")):
            raise ValueError("start_url hostname is not permitted")
        try:
            addr = ipaddress.ip_address(hostname)
        except ValueError:
            return v  # Domain name (not an IP literal) — allowed
        if addr.is_private or addr.is_loopback or addr.is_link_local:
            raise ValueError("start_url must not target private or reserved IP ranges")
        return v


# ---------------------------------------------------------------------------
# Logs & URLs
# ---------------------------------------------------------------------------

class JobLogEntry(BaseModel):
    """A single structured log entry emitted during a scrape job."""

    level: Literal["info", "warning", "error"] = Field(..., description="Log severity level.")
    message: str = Field(..., description="Human-readable log message.")
    url: str | None = Field(None, description="URL associated with this log entry, if applicable.")
    timestamp: str | None = Field(None, description="ISO-8601 timestamp of the log entry.")


class JobUrlState(BaseModel):
    """URL discovery state for a scrape job."""

    # DB stores keys 'found' and 'scraped'; accept both spellings.
    discovered: list[str] = Field(
        default_factory=list,
        description="All discovered listing URLs.",
        validation_alias=AliasChoices("discovered", "found"),
    )
    visited: list[str] = Field(
        default_factory=list,
        description="URLs successfully fetched.",
        validation_alias=AliasChoices("visited", "scraped"),
    )
    failed: list[str] = Field(default_factory=list, description="URLs that failed to fetch.")


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------

class JobProgress(BaseModel):
    """Real-time progress counters for a running job."""

    pages_visited: int = Field(0, ge=0, description="Number of pages fetched so far.")
    listings_found: int = Field(0, ge=0, description="Number of listing URLs discovered.")
    listings_scraped: int = Field(0, ge=0, description="Number of listings successfully scraped.")
    errors: int = Field(0, ge=0, description="Number of errors encountered.")
    warnings: int = Field(0, ge=0, description="Listing pages that could not be fetched or had no data.")
    new_listings: int = Field(0, ge=0, description="Listings seen for the first time.")
    # None on jobs that ran before these were recorded, which is not the same as zero.
    changed_listings: int | None = Field(None, ge=0, description="Stored listings whose content changed.")
    unchanged_listings: int | None = Field(None, ge=0, description="Stored listings found exactly as they were.")
    reactivated_listings: int | None = Field(None, ge=0, description="Removed listings that came back.")
    removed_listings: int | None = Field(
        None, ge=0, description="Listings retired by this run: gone from the site, sold, or URL changed."
    )
    skipped_sold: int | None = Field(None, ge=0, description="Pages ignored because the source marks them sold/rented.")
    removal_blocked: bool | None = Field(
        None, description="True when a safety limit stopped the automatic removal of missing listings."
    )


# ---------------------------------------------------------------------------
# Read (detail)
# ---------------------------------------------------------------------------

class JobRead(BaseModel):
    """Full scrape job detail response."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    site_key: str
    base_url: str | None = None
    start_url: str
    max_pages: int
    status: JobStatus
    progress: JobProgress | None = None
    config: JobConfig | None = None
    logs: list[JobLogEntry] | None = Field(None, description="Structured log entries produced during scraping.")
    urls: JobUrlState | None = Field(None, description="Discovered and visited URL state.")

    @field_validator("logs", mode="before")
    @classmethod
    def _flatten_logs(cls, v: Any) -> Any:
        """DB stores logs as {errors:[...], warnings:[...], info:[...]}; flatten to a list."""
        if not isinstance(v, dict):
            return v
        level_map = {
            "errors": "error",
            "error": "error",
            "warnings": "warning",
            "warning": "warning",
            "info": "info",
            "infos": "info",  # normaliza chave suja gerada por bug anterior no add_log
        }
        flat: list[dict[str, Any]] = []
        for key, entries in v.items():
            level = level_map.get(key)
            if level is None:
                # Chave desconhecida — descarta em vez de passar valor inválido ao Literal
                continue
            for entry in (entries or []):
                flat.append({**entry, "level": level})
        return flat
    error_message: str | None = Field(None, description="Terminal error message when status='failed'.")
    execution_id: str | None = None
    attempt_count: int = 0
    dispatch_attempts: int = 0
    dispatched_at: datetime | None = None
    started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None


# ---------------------------------------------------------------------------
# Read (list)
# ---------------------------------------------------------------------------

class JobListRead(BaseModel):
    """Compact scrape job schema for paginated list views."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    site_key: str
    status: JobStatus
    progress: JobProgress | None = None
    attempt_count: int = 0
    dispatch_attempts: int = 0
    started_at: datetime | None = None
    last_heartbeat_at: datetime | None = None
    cancel_requested_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None
