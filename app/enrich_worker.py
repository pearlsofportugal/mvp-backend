"""Cloud Run Job entrypoint: AI SEO enrichment (multi-locale) outside the API service.

Selects listings that still have no translations (or all of them with --force), enriches a few at a
time and commits each listing on its own, so an execution can be stopped, retried or re-run and it
simply continues with whatever is still pending.

    python -m app.enrich_worker                          # every pending listing
    python -m app.enrich_worker --partner realkey        # one site (comma-separated for several)
    python -m app.enrich_worker --force --partner habita # regenerate even the enriched ones
    python -m app.enrich_worker --skip-stale             # only listings with no copy yet

By default the run also refreshes *stale* copy: listings whose prompt inputs changed since the text was
written (see app.services.ai_staleness_service). Listings the model keeps failing on back off (12h, 24h,
48h, 96h) and are given up on after 5 attempts until forced.
"""
import argparse
import asyncio
import sys
from typing import Sequence
from uuid import UUID

from sqlalchemy import select

from app.core.exceptions import AIBudgetExceededError, EnrichmentError
from app.core.lifecycle import STATUS_ACTIVE
from app.core.logging import get_logger
from app.core.run_lock import single_run
from app.models.listing_model import Listing
from app.schemas.ai_enrichment_schema import _ALL_LOCALES, ListingTranslationRequest
from app.services.ai_enrichment_service import enrich_listing_translations
from app.services.ai_staleness_service import adopt_legacy_hashes, record_failure, retry_eligible, stale_ids

logger = get_logger(__name__)

CHUNK = 50  # listings selected per query
RATE_LIMIT_RETRIES = 4
RATE_LIMIT_PAUSE_SECONDS = 20


async def pending_ids(db, partners: Sequence[str], force: bool, skip: set[UUID], limit: int) -> list[UUID]:
    """Listings still to process, oldest first, never one already handled in this run.

    Only active listings: a removed one is off the market, so generating copy for it is wasted spend.
    Without ``force`` a listing that keeps failing is skipped while it backs off (and once given up on).
    """
    stmt = select(Listing.id).where(Listing.status == STATUS_ACTIVE)
    if not force:
        stmt = stmt.where(Listing.enriched_translations.is_(None), retry_eligible())
    if partners:
        stmt = stmt.where(Listing.source_partner.in_(partners))
    if skip:
        stmt = stmt.where(Listing.id.not_in(skip))
    stmt = stmt.order_by(Listing.created_at.asc()).limit(limit)
    return list((await db.execute(stmt)).scalars().all())


async def enrich_one(listing_id: UUID, locales: list[str], force: bool) -> str:
    """'enriched', 'skipped', 'failed' or 'budget' for one listing. The Gemini rate limiter rejects
    instead of waiting, so a rejected call is retried after a pause; 'budget' means today's AI limit
    was reached and the run should stop (retrying would only hit the same wall)."""
    from app.database import async_session_factory
    from app.repositories.listings_repository import ListingRepository

    for attempt in range(1, RATE_LIMIT_RETRIES + 1):
        try:
            async with async_session_factory() as db:
                listing = await ListingRepository.get_listing_by_id(db, listing_id)
                if listing is None:
                    return "skipped"
                preview = await enrich_listing_translations(
                    listing, ListingTranslationRequest(listing_id=listing_id, locales=locales, apply=False, force=force)
                )
                if not preview.locales_generated:
                    return "skipped"
                await enrich_listing_translations(
                    listing,
                    ListingTranslationRequest(listing_id=listing_id, locales=locales, apply=True,
                                              translation_values=preview.results),
                )
                await db.commit()
                return "enriched"
        except AIBudgetExceededError as exc:
            logger.warning("AI daily budget reached, stopping: %s", exc)
            return "budget"
        except EnrichmentError as exc:
            if "rate limit" in str(exc).lower() and attempt < RATE_LIMIT_RETRIES:
                await asyncio.sleep(RATE_LIMIT_PAUSE_SECONDS)
                continue
            logger.warning("enrichment failed for %s: %s", listing_id, exc)
            if "rate limit" not in str(exc).lower():  # a rejected-by-our-own-limiter call says nothing about the listing
                await record_failure(listing_id, str(exc))
            return "failed"
        except Exception as exc:  # one bad listing must not stop the run
            logger.warning("enrichment failed for %s: %s", listing_id, exc)
            await record_failure(listing_id, f"{type(exc).__name__}: {exc}")
            return "failed"
    return "failed"


async def run(
    partners: Sequence[str], locales: list[str], force: bool, concurrency: int, limit: int,
    include_stale: bool = False,
) -> dict[str, int]:
    from app.database import async_session_factory

    counts = {"enriched": 0, "skipped": 0, "failed": 0}
    seen: set[UUID] = set()
    gate = asyncio.Semaphore(concurrency)
    budget_hit = asyncio.Event()

    async def worker(lid: UUID, force_this: bool) -> None:
        async with gate:
            if budget_hit.is_set():
                return  # the limit was hit by a sibling: leave this one pending for tomorrow
            outcome = await enrich_one(lid, locales, force_this)
            if outcome == "budget":
                budget_hit.set()  # not counted: the listing stays pending
            else:
                counts[outcome] += 1

    stale_queue: list[UUID] | None = None  # filled once the listings with no copy at all are done
    while limit <= 0 or len(seen) < limit:
        room = CHUNK if limit <= 0 else min(CHUNK, limit - len(seen))
        if stale_queue is None:
            async with async_session_factory() as db:
                ids = await pending_ids(db, partners, force, seen, room)
            force_this = force
            if not ids:
                if not include_stale or force:  # --force already regenerates everything
                    break
                async with async_session_factory() as db:
                    adopted = await adopt_legacy_hashes(db, partners)
                    stale_queue = await stale_ids(db, partners, seen, 0 if limit <= 0 else limit - len(seen))
                print(f"adopted={adopted} stale={len(stale_queue)}", flush=True)
                continue
        else:
            ids, stale_queue = stale_queue[:room], stale_queue[room:]
            force_this = True  # a stale listing is regenerated in every requested locale
            if not ids:
                break
        seen.update(ids)
        await asyncio.gather(*(worker(lid, force_this) for lid in ids))
        print(f"processed={len(seen)} enriched={counts['enriched']} skipped={counts['skipped']} "
              f"failed={counts['failed']}", flush=True)
        if budget_hit.is_set():
            print("stopped: daily AI budget reached; the remaining listings stay pending", flush=True)
            break
    return counts


RUN_LOCK_NAME = "enrich_worker"


async def run_locked(
    partners: Sequence[str], locales: list[str], force: bool, concurrency: int, limit: int,
    include_stale: bool = False,
) -> dict[str, int] | None:
    """``run`` guarded so two executions (a scheduled one overlapping a manual or a slow one) never work
    on the same listings at once. Returns None when another run holds the lock."""
    async with single_run(RUN_LOCK_NAME) as acquired:
        if not acquired:
            print("another enrich_worker run is in progress; nothing to do", flush=True)
            return None
        return await run(partners, locales, force, concurrency, limit, include_stale=include_stale)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the AI SEO enrichment over pending listings")
    parser.add_argument("--partner", default="", help="comma-separated source partners (default: all)")
    parser.add_argument("--locales", default=",".join(_ALL_LOCALES), help="comma-separated locales")
    parser.add_argument("--force", action="store_true", help="regenerate listings that are already enriched too")
    parser.add_argument("--concurrency", type=int, default=3,
                        help="listings enriched at the same time (the API-wide limit is 20 Gemini calls/minute)")
    parser.add_argument("--limit", type=int, default=0, help="stop after this many listings (0 = no limit)")
    parser.add_argument("--skip-stale", action="store_true",
                        help="do not refresh copy whose source data changed (only listings with no copy yet)")
    args = parser.parse_args()

    partners = [p.strip() for p in args.partner.split(",") if p.strip()]
    locales = [loc.strip() for loc in args.locales.split(",") if loc.strip()]
    counts = asyncio.run(run_locked(partners, locales, args.force, max(1, args.concurrency), args.limit,
                                    include_stale=not args.skip_stale))
    if counts is None:
        return  # another run is already working: a clean exit, not a failure
    print(f"done: {counts}", flush=True)
    if counts["failed"] and not counts["enriched"]:
        sys.exit(1)  # nothing worked: let Cloud Run mark the execution as failed


if __name__ == "__main__":
    main()
