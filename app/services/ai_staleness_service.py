"""Which listings the AI worker should (re)process, and the bookkeeping that keeps that honest.

Three ideas:

* **Stale** — a listing is stale when it already has AI copy but the facts the prompt is written from
  have changed since (``Listing.ai_input_hash`` differs from the hash of today's values). Only those
  are regenerated; the old copy keeps being served until then.
* **Adoption** — listings enriched before the hash existed have none. They are stamped with the hash of
  their *current* data (without calling the model), otherwise the first run would regenerate the whole
  catalogue. ``updated_at`` is left untouched: it is a promise to the WordPress sync, and this is
  bookkeeping, not a content change.
* **Backoff** — a listing the model keeps failing on is retried after 12h, 24h, 48h, 96h and then left
  alone until someone forces it, instead of burning calls every night.
"""
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import and_, bindparam, or_, select, update
from sqlalchemy.orm import load_only

from app.core.lifecycle import STATUS_ACTIVE
from app.models.listing_model import Listing
from app.utils.ai_input_hash import AI_INPUT_FIELDS, compute_ai_input_hash

MAX_FAILED_ATTEMPTS = 5
BACKOFF_BASE = timedelta(hours=12)
_ERROR_MAX_CHARS = 500

_HASH_COLUMNS = [getattr(Listing, f) for f in AI_INPUT_FIELDS] + [
    Listing.description, Listing.description_clean, Listing.raw_description,
]


def backoff_delay(failed_attempts: int) -> timedelta:
    """How long to wait after the n-th consecutive failure before trying the listing again."""
    return BACKOFF_BASE * (2 ** max(0, failed_attempts - 1))


def retry_eligible(now: datetime | None = None):
    """SQL condition: healthy, or failed long enough ago for its backoff, and not given up on."""
    now = now or datetime.now(timezone.utc)
    clauses = [Listing.ai_failed_attempts == 0]
    for attempts in range(1, MAX_FAILED_ATTEMPTS):
        clauses.append(and_(
            Listing.ai_failed_attempts == attempts,
            or_(Listing.ai_last_failed_at.is_(None), Listing.ai_last_failed_at <= now - backoff_delay(attempts)),
        ))
    return or_(*clauses)


def _scope(stmt, partners: Sequence[str]):
    stmt = stmt.where(Listing.status == STATUS_ACTIVE)
    if partners:
        stmt = stmt.where(Listing.source_partner.in_(partners))
    return stmt


async def adopt_legacy_hashes(db, partners: Sequence[str]) -> int:
    """Stamp listings that were enriched before the hash existed with the hash of their current data."""
    stmt = _scope(
        select(Listing).options(load_only(Listing.id, *_HASH_COLUMNS))
        .where(Listing.enriched_translations.is_not(None), Listing.ai_input_hash.is_(None)),
        partners,
    )
    rows = (await db.execute(stmt)).scalars().all()
    if not rows:
        return 0
    table = Listing.__table__  # Core executemany: the ORM bulk-by-PK path cannot take an expression value
    await db.execute(
        update(table)
        .where(table.c.id == bindparam("b_id"))
        # updated_at set to itself: an explicit value stops the column's onupdate from bumping it
        .values(ai_input_hash=bindparam("b_hash"), updated_at=table.c.updated_at),
        [{"b_id": row.id, "b_hash": compute_ai_input_hash(row)} for row in rows],
    )
    await db.commit()
    return len(rows)


async def stale_ids(db, partners: Sequence[str], skip: set[UUID], limit: int = 0) -> list[UUID]:
    """Enriched, active listings whose prompt inputs changed since the copy was written (oldest first)."""
    stmt = _scope(
        select(Listing).options(load_only(Listing.id, Listing.ai_input_hash, *_HASH_COLUMNS))
        .where(
            Listing.enriched_translations.is_not(None),
            Listing.ai_input_hash.is_not(None),
            retry_eligible(),
        ),
        partners,
    )
    if skip:
        stmt = stmt.where(Listing.id.not_in(skip))
    stmt = stmt.order_by(Listing.created_at.asc())
    stale: list[UUID] = []
    for row in (await db.execute(stmt)).scalars():
        if compute_ai_input_hash(row) != row.ai_input_hash:
            stale.append(row.id)
            if 0 < limit <= len(stale):
                break
    return stale


async def record_failure(listing_id: UUID, error: str) -> None:
    """Count one failed attempt for the backoff. Own session; never raises."""
    from app.core.logging import get_logger
    from app.database import async_session_factory

    try:
        async with async_session_factory() as db:
            await db.execute(
                update(Listing).where(Listing.id == listing_id)
                .values(
                    ai_failed_attempts=Listing.ai_failed_attempts + 1,
                    ai_last_failed_at=datetime.now(timezone.utc),
                    ai_last_error=error[:_ERROR_MAX_CHARS],
                    updated_at=Listing.updated_at,
                )
                .execution_options(synchronize_session=False)
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — bookkeeping must not turn one failure into two
        get_logger(__name__).error("Could not record AI failure for %s: %s", listing_id, exc)


def stamp_success(listing: Any) -> None:
    """Mark the listing's AI copy as written from today's data and clear its failure state."""
    listing.ai_input_hash = compute_ai_input_hash(listing)
    listing.ai_enriched_at = datetime.now(timezone.utc)
    listing.ai_failed_attempts = 0
    listing.ai_last_failed_at = None
    listing.ai_last_error = None
