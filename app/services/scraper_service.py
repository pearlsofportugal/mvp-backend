"""Scraper service — orchestrates scraping jobs via BackgroundTasks.

This service:
1. Runs as an async background task (scheduled via FastAPI BackgroundTasks)
2. Uses EthicalScraper for rate-limited, robots.txt-respecting HTTP requests
3. Parses HTML via parser_service
4. Normalizes via mapper_service
5. Persists to DB with deduplication (upsert on source_url)
6. Tracks price history on updates
7. Updates job progress in real-time

NOTE: Since EthicalScraper uses synchronous `requests`, we wrap blocking calls
with `asyncio.to_thread()` to avoid blocking the event loop.
"""
import asyncio
import re
import traceback
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import selectinload
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.core.lifecycle import GONE_STATUSES, STATUS_ACTIVE, STATUS_REMOVED
from app.models.listing_change_model import (
    CHANGE_NEW,
    REASON_GONE,
    REASON_SOLD,
    REASON_URL_CHANGED,
    ListingChange,
)
from app.core.logging import get_logger, set_correlation_id
from app.crawler.confidence import calculate_confidence, log_low_confidence_scores
from app.database import async_session_factory, engine
from app.models.listing_model import Listing
from app.models.media_model import MediaAsset
from app.models.price_history_model import PriceHistory
from app.models.scrape_job_model import ScrapeJob
from app.models.site_config_model import SiteConfig
from app.repositories.listings_repository import ListingRepository
from app.repositories.sold_listing_repository import SoldListingRepository
from app.services.email_service import send_job_notification
from app.services.ethics_service import EthicalScraper
from app.services.playwright_scraper import BROWSER_USER_AGENT, PlaywrightScraper
from app.services.mapper_service import (
    is_junk_listing,
    missing_critical_schema_fields,
    normalize_partner_payload,
    schema_to_listing_dict,
)
from app.services.parser_service import parse_listing_links, parse_listing_page, parse_next_page
from app.utils.site_selectors import effective_selectors
from app.utils.content_hash import CONTENT_FIELDS, compute_content_hash
from app.utils.listing_diff import diff_content
from app.services.sitemap_service import fetch_sitemap_urls
from app.services.feed_service import FeedError, parse_kyero_feed, select_districts
from app.services.scrape_job_event_service import record_event

logger = get_logger(__name__)

# Boolean amenity flags derived from keyword presence: absence of a match is
# itself meaningful ("not found on this scrape"), unlike other scalar fields
# where a None can just mean a flaky/partial extraction. These must always be
# overwritten on update — otherwise a feature detected once (e.g. has_pool)
# can never be cleared by a later scrape where the site no longer mentions it.
_FEATURE_FLAG_FIELDS = frozenset({
    "has_garage", "has_elevator", "has_balcony", "has_air_conditioning", "has_pool", "has_garden",
})

# Some partner sitemaps never remove sold/reserved listings, so a URL
# confirmed sold keeps costing a full fetch (ethical delay + JS render) on
# every scrape forever. Once confirmed, skip it outright for this many days
# before re-checking — long enough to avoid re-paying the cost every run,
# short enough that a relisted property isn't missed indefinitely.
SOLD_URL_CACHE_TTL_DAYS = 14

# What a scrape did to one listing (see _persist_listing)
OUTCOME_NEW = "new"
OUTCOME_CHANGED = "changed"
OUTCOME_UNCHANGED = "unchanged"
OUTCOME_REACTIVATED = "reactivated"


async def recover_stale_jobs(db: AsyncSession) -> int:
    """Mark running jobs as failed if their heartbeat has gone silent.

    A job is only considered stale when its last_heartbeat_at is older than
    STALE_THRESHOLD_SECONDS. This avoids a split-brain problem in multi-instance
    deployments (e.g. Cloud Run autoscaling): a new instance that starts while
    another instance is actively running a job must not mark that job as failed
    just because it sees status='running' on startup.

    A job with a recent heartbeat is alive on another instance — leave it alone.
    A job with no heartbeat at all (never started) is always considered stale.
    """
    STALE_THRESHOLD_SECONDS = settings.scrape_job_stale_after_seconds
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=STALE_THRESHOLD_SECONDS)

    stale_jobs = (
        await db.execute(
            select(ScrapeJob).where(
                ScrapeJob.status == "running",
                (ScrapeJob.last_heartbeat_at == None) | (ScrapeJob.last_heartbeat_at < cutoff),  # noqa: E711
            )
        )
    ).scalars().all()

    for job in stale_jobs:
        job.mark_failed("Job marked failed after stale heartbeat timeout.")

    if stale_jobs:
        await db.commit()
        logger.warning("Recovered %d stale scrape job(s)", len(stale_jobs))

    return len(stale_jobs)


async def run_scrape_job(job_id: str) -> None:
    """Entry point for background scraping job.

    FIX: Abre uma única sessão de DB para toda a duração do job, em vez de
    abrir/fechar uma sessão por cada operação auxiliar.
    """
    set_correlation_id(job_id)
    logger.info("Starting scrape job %s", job_id)

    # ÚNICA sessão para todo o job — todas as funções auxiliares recebem-na como argumento
    async with async_session_factory() as db:
        try:
            result = await db.execute(select(ScrapeJob).where(ScrapeJob.id == UUID(job_id)))
            job = result.scalar_one_or_none()
            if not job:
                logger.error("Job %s not found", job_id)
                return

            if job.status == "cancelled":
                logger.info("Job %s was cancelled before execution started", job_id)
                return

            if job.status != "pending":
                logger.warning("Job %s is in status '%s' and will not be started again", job_id, job.status)
                return

            site_result = await db.execute(
                select(SiteConfig).where(
                    SiteConfig.key == job.site_key,
                    SiteConfig.is_active.is_(True),
                )
            )
            site_config = site_result.scalar_one_or_none()
            if not site_config:
                job.mark_failed(f"Site config '{job.site_key}' not found or inactive")
                await db.commit()
                return

            job.mark_running()
            await record_event(db, job.id, "started", "Scrape worker started")
            await db.commit()

            await _run_scrape_async(
                db=db,
                job_id=str(job.id),
                site_key=job.site_key,
                base_url=site_config.base_url,
                start_url=job.start_url,
                max_pages=job.max_pages,
                selectors=site_config.selectors,
                extraction_mode=site_config.extraction_mode,
                link_pattern=site_config.link_pattern,
                image_filter=site_config.image_filter,
                image_exclude_filter=site_config.image_exclude_filter,
                config=job.config or {},
                pagination_type=site_config.pagination_type,
                pagination_param=site_config.pagination_param,
                request_headers=site_config.request_headers or {},
                use_js_render=site_config.use_js_render,
            )

        except Exception as e:
            logger.error("Job %s failed: %s", job_id, str(e), exc_info=True)
            try:
                await db.rollback()
                result = await db.execute(select(ScrapeJob).where(ScrapeJob.id == UUID(job_id)))
                job = result.scalar_one_or_none()
                if job and job.status == "running":
                    job.mark_failed(str(e))
                    await record_event(db, job.id, "failed", str(e), level="error")
                    await db.commit()
            except Exception:
                logger.exception("Failed to mark job %s as failed during recovery", job_id)


# query_param / incremental_path pagination has no "next" link to follow: past the last
# page a site serves an empty page or repeats the last one, and the crawl used to run on
# to max_pages (barcelcasa: 60 pages for 17). Two in a row, not one, so a single page
# that fails to render does not end the crawl early.
MAX_EMPTY_PAGES = 2


def next_empty_page_streak(streak: int, new_links: list[str]) -> int:
    """Consecutive listing pages that brought no listing URL not already seen."""
    return 0 if new_links else streak + 1


async def _fetch_html(
    scraper: "EthicalScraper | PlaywrightScraper", url: str, ready_selector: str | None = None
) -> str | None:
    """Unified fetch that works for both EthicalScraper and PlaywrightScraper.

    Returns the HTML string, or None on failure/block.
    EthicalScraper is synchronous so it runs in a thread; PlaywrightScraper is async.
    ``ready_selector`` (Playwright only) is what to wait for on this page; listing
    pages pass their link selector so the cards are rendered before parsing.
    """
    if isinstance(scraper, PlaywrightScraper):
        return await scraper.get_html(url, content_ready_selector=ready_selector)
    response = await asyncio.to_thread(scraper.get, url)
    return response.text if response else None


async def _run_scrape_async(
    db: AsyncSession,
    job_id: str,
    site_key: str,
    base_url: str,
    start_url: str,
    max_pages: int,
    selectors: dict[str, Any],
    extraction_mode: str,
    link_pattern: str | None,
    image_filter: str | None,
    image_exclude_filter: str | None,
    config: dict[str, Any],
    pagination_type: str = "html_next",
    pagination_param: str | None = None,
    request_headers: dict[str, str] | None = None,
    use_js_render: bool = False,
) -> None:
    """Async scraping loop — recebe a sessão DB existente em vez de abrir novas."""
    if extraction_mode not in ("direct", "section"):
        logger.warning("Unknown extraction_mode '%s' for job %s — defaulting to 'direct'", extraction_mode, job_id)
        extraction_mode = "direct"

    if use_js_render:
        scraper: EthicalScraper | PlaywrightScraper = PlaywrightScraper(
            min_delay=config.get("min_delay") or settings.default_min_delay,
            max_delay=config.get("max_delay") or settings.default_max_delay,
            timeout=settings.playwright_timeout,
            extra_headers=request_headers or {},
            content_ready_selector=selectors.get("title_selector") or selectors.get("price_selector"),
        )
        logger.info("Job %s using PlaywrightScraper (JS rendering enabled)", job_id)
    else:
        scraper = EthicalScraper(
            min_delay=config.get("min_delay") or settings.default_min_delay,
            max_delay=config.get("max_delay") or settings.default_max_delay,
            user_agent=config.get("user_agent") or settings.default_user_agent,
            timeout=settings.request_timeout,
            extra_headers=request_headers or {},
        )

    # Load the job object ONCE and reuse it throughout — eliminates N+1 SELECT queries.
    job_result = await db.execute(select(ScrapeJob).where(ScrapeJob.id == UUID(job_id)))
    job = job_result.scalar_one_or_none()

    try:
        if not job:
            logger.error("Job %s not found at scrape start", job_id)
            return

        full_selectors = effective_selectors(selectors, link_pattern, image_filter, image_exclude_filter)

        current_url = start_url
        pages_visited = 0
        listings_found = 0
        listings_scraped = 0
        errors = 0
        warnings = 0
        new_count = 0
        updated_count = 0

        job.touch_heartbeat()
        await db.commit()

        # ── Sitemap mode ────────────────────────────────────────────────────
        visited_page_urls: set[str] = set()   # pagination page URLs visited this job
        seen_listing_urls: set[str] = set()   # listing detail URLs seen across all pages
        if pagination_type == "sitemap":
            await _run_sitemap_scrape(
                db=db,
                job=job,
                job_id=job_id,
                site_key=site_key,
                sitemap_url=start_url,
                full_selectors=full_selectors,
                extraction_mode=extraction_mode,
                link_pattern=link_pattern,
                scraper=scraper,
            )
            return
        # ── Feed mode ───────────────────────────────────────────────────────
        if pagination_type == "feed":
            await _run_feed_scrape(
                db=db,
                job=job,
                job_id=job_id,
                site_key=site_key,
                feed_url=start_url,
                selectors=selectors,
                scraper=scraper,
            )
            return
        # ────────────────────────────────────────────────────────────────────

        job_cancelled = False
        pagination_incomplete = False
        empty_page_streak = 0
        for page_num in range(max_pages):
            # Re-read only status/cancel fields — lightweight scalar query
            if await _check_job_cancelled(db, job_id):
                logger.info("Job %s was cancelled", job_id)
                job_cancelled = True
                break

            job.touch_heartbeat()
            await db.commit()

            logger.info("Scraping page %d: %s", page_num + 1, current_url)

            # Guard: stop if we've already visited this pagination URL this job.
            # Uses a local set so it works for both EthicalScraper and PlaywrightScraper
            # and catches URL normalization variants (e.g. ordem-1/pagina-1 vs pagina-1
            # resolving to the same page via a mis-configured next_page_selector).
            if current_url in visited_page_urls:
                logger.info("Pagination page already visited — stopping: %s", current_url)
                break
            visited_page_urls.add(current_url)

            html = await _fetch_html(scraper, current_url, ready_selector=full_selectors.get("listing_link_selector"))
            if not html:
                logger.warning("Failed to fetch page: %s", current_url)
                errors += 1
                job.update_progress(
                    pages_visited=pages_visited,
                    listings_found=listings_found,
                    listings_scraped=listings_scraped,
                    errors=errors,
                )
                job.touch_heartbeat()

                if page_num == 0:
                    # The very first page is unreachable — there is nothing to
                    # salvage and no way to tell a misconfigured start_url from
                    # a site that's fully down, so this is a genuine failure.
                    job.add_log("error", f"Failed to fetch page: {current_url}", current_url)
                    await db.commit()
                    await _fail_job(db, job, f"Failed to fetch page: {current_url}")
                    return

                # A later page failing is a transient blip (timeout, momentary
                # block), not proof the whole crawl is broken. Stop paginating
                # here but still complete the job with whatever was already
                # scraped, instead of discarding a mostly-successful run.
                # seen_listing_urls is now an incomplete view of what's live on
                # the site (we never reached the remaining pages), so the
                # auto-delete safety net must be skipped — same reasoning as a
                # cancelled job.
                job.add_log(
                    "warning",
                    f"Failed to fetch page {page_num + 1} — stopping pagination early, "
                    f"job will complete with partial results: {current_url}",
                    current_url,
                )
                await db.commit()
                pagination_incomplete = True
                break

            pages_visited += 1

            links = parse_listing_links(html, base_url, full_selectors)

            # Deduplicate listing URLs across pages: if the paginator cycles or
            # two pagination page URLs serve identical content, avoid double-counting
            # listings_found and redundant per-listing HTTP fetches.
            new_links = [link for link in links if link not in seen_listing_urls]
            seen_listing_urls.update(new_links)

            duplicate_count = len(links) - len(new_links)
            if duplicate_count:
                logger.info(
                    "Page %d: %d links found, %d already seen — skipping duplicates",
                    page_num + 1, len(links), duplicate_count,
                )

            listings_found += len(new_links)
            empty_page_streak = next_empty_page_streak(empty_page_streak, new_links)

            # Batch-track found URLs — single commit per page
            for link in new_links:
                job.add_url("found", link)
            job.touch_heartbeat()
            await db.commit()

            for link in new_links:
                if await _check_job_cancelled(db, job_id):
                    job_cancelled = True
                    break

                scraped, errored, warned, is_new = await _process_listing_url(
                    db, job, job_id, site_key, scraper, link, full_selectors, extraction_mode
                )
                if scraped:
                    listings_scraped += 1
                    if is_new:
                        new_count += 1
                    else:
                        updated_count += 1
                if errored:
                    errors += 1
                if warned:
                    warnings += 1
                if scraped or errored or warned:
                    job.update_progress(
                        pages_visited=pages_visited,
                        listings_found=listings_found,
                        listings_scraped=listings_scraped,
                        errors=errors,
                        warnings=warnings,
                        new_listings=new_count,
                        updated_listings=updated_count,
                    )

            if empty_page_streak >= MAX_EMPTY_PAGES:
                logger.info(
                    "Job %s: %d consecutive pages without new listings — end of listing, stopping at page %d",
                    job_id, empty_page_streak, page_num + 1,
                )
                break

            # ---------- PAGINATION UNIVERSAL ----------
            if pagination_type == "incremental_path":
                current_url = f"{start_url.rstrip('/')}/{page_num + 2}"
            elif pagination_type == "query_param" and pagination_param:
                sep = "&" if "?" in start_url else "?"
                current_url = f"{start_url}{sep}{pagination_param}={page_num + 2}"
            elif pagination_type == "html_next":
                next_url = parse_next_page(html, base_url, full_selectors)
                if not next_url:
                    logger.info("No more pages — stopping")
                    break
                # Guard: if the selector is too broad and returns an already-visited
                # URL (e.g. a "previous" page link), treat it as end-of-pagination.
                if next_url in visited_page_urls:
                    logger.info("Next-page URL already visited — stopping: %s", next_url)
                    break
                current_url = next_url
            else:
                logger.warning("Unknown pagination_type %s — stopping", pagination_type)
                await _fail_job(db, job, f"Unknown pagination_type: {pagination_type}")
                return
        deleted_count = 0
        if job_cancelled or pagination_incomplete:
            reason = (
                "job was cancelled"
                if job_cancelled
                else "pagination stopped early after a page fetch failure"
            )
            logger.info("Job %s: skipping auto-delete — %s", job_id, reason)
            job.add_log("info", f"Auto-delete skipped: {reason} before the crawl finished")
        else:
            deleted_count = await _remove_missing_listings(
                db=db,
                job=job,
                site_key=site_key,
                discovered_urls=seen_listing_urls,
                listing_id_pattern=full_selectors.get("listing_id_pattern"),
            )
        # Sempre actualiza o progress final antes de completar o job —
        # independentemente de ter havido deletes ou não.
        # Garante que pages_visited reflecte as páginas realmente visitadas
        # e não o último valor intermédio guardado dentro do loop.
        job.update_progress(
            pages_visited=pages_visited,
            listings_found=listings_found,
            listings_scraped=listings_scraped,
            errors=errors,
            warnings=warnings,
            new_listings=new_count,
            updated_listings=updated_count,
            deleted_listings=deleted_count,
        )
        await db.commit()
        await _complete_job(db, job)

    except Exception as e:
        logger.error("Scraping error: %s\n%s", str(e), traceback.format_exc())
        await db.rollback()
        if job:
            await _fail_job(db, job, str(e))
    finally:
        if isinstance(scraper, PlaywrightScraper):
            await scraper.close()
        else:
            scraper.close()


# ---------------------------------------------------------------------------
# Funções auxiliares — recebem db: AsyncSession, sem abrir sessões próprias
# ---------------------------------------------------------------------------

async def _run_sitemap_scrape(
    db: AsyncSession,
    job: ScrapeJob,
    job_id: str,
    site_key: str,
    sitemap_url: str,
    full_selectors: dict[str, Any],
    extraction_mode: str,
    link_pattern: str | None,
    scraper: "EthicalScraper | PlaywrightScraper",
) -> None:
    """Fetch all property URLs from a sitemap XML and scrape each detail page."""
    logger.info("Sitemap mode — fetching: %s", sitemap_url)

    # Sitemap XML is always static — use EthicalScraper regardless of JS mode.
    # If scraper is a PlaywrightScraper, create a dedicated EthicalScraper for the
    # sitemap fetch and close it when done (owned_sitemap_scraper=True). That one
    # presents the same browser User-Agent and headers as the Playwright scraper
    # fetching this site's pages: sites that block a bot UA (mysquare answers 403
    # to robots.txt and the sitemap) would otherwise yield zero URLs.
    owned_sitemap_scraper = not isinstance(scraper, EthicalScraper)
    sitemap_scraper: EthicalScraper = (
        scraper  # type: ignore[assignment]
        if isinstance(scraper, EthicalScraper)
        else EthicalScraper(user_agent=BROWSER_USER_AGENT, extra_headers=scraper.extra_headers)
    )
    try:
        try:
            urls = await asyncio.to_thread(
                fetch_sitemap_urls, sitemap_url, link_pattern, sitemap_scraper
            )
        except Exception as e:
            logger.error("Failed to fetch sitemap %s: %s", sitemap_url, str(e))
            await _fail_job(db, job, f"Sitemap fetch failed: {e}")
            return

        if not urls:
            logger.warning("Sitemap returned 0 matching URLs for job %s", job_id)
            await _complete_job(db, job)
            return

        logger.info("Sitemap: %d property URLs to scrape for job %s", len(urls), job_id)

        listings_found = len(urls)
        listings_scraped = 0
        errors = 0
        warnings = 0
        new_count = 0
        updated_count = 0

        for url in urls:
            job.add_url("found", url)
        job.update_progress(
            pages_visited=1,
            listings_found=listings_found,
            listings_scraped=0,
            errors=0,
        )
        job.touch_heartbeat()
        await db.commit()

        job_cancelled = False
        for link in urls:
            if await _check_job_cancelled(db, job_id):
                logger.info("Job %s was cancelled", job_id)
                job_cancelled = True
                break

            scraped, errored, warned, is_new = await _process_listing_url(
                db, job, job_id, site_key, scraper, link, full_selectors, extraction_mode
            )
            if scraped:
                listings_scraped += 1
                if is_new:
                    new_count += 1
                else:
                    updated_count += 1
            if errored:
                errors += 1
            if warned:
                warnings += 1
            if scraped or errored or warned:
                job.update_progress(
                    pages_visited=1,
                    listings_found=listings_found,
                    listings_scraped=listings_scraped,
                    errors=errors,
                    warnings=warnings,
                    new_listings=new_count,
                    updated_listings=updated_count,
                )
        deleted_count = 0
        if job_cancelled:
            logger.info(
                "Job %s: skipping auto-delete — job was cancelled before the crawl finished",
                job_id,
            )
            job.add_log(
                "info",
                "Auto-delete skipped: job was cancelled before the crawl finished",
            )
        else:
            deleted_count = await _remove_missing_listings(
                db=db,
                job=job,
                site_key=site_key,
                discovered_urls=set(urls),   # urls já é a lista completa do sitemap
                listing_id_pattern=full_selectors.get("listing_id_pattern"),
            )
        if deleted_count:
            job.update_progress(
                pages_visited=1,
                listings_found=listings_found,
                listings_scraped=listings_scraped,
                errors=errors,
                warnings=warnings,
                new_listings=new_count,
                updated_listings=updated_count,
                deleted_listings=deleted_count,
            )
            await db.commit()
        await _complete_job(db, job)
    finally:
        if owned_sitemap_scraper:
            sitemap_scraper.close()


async def _run_feed_scrape(
    db: AsyncSession,
    job: ScrapeJob,
    job_id: str,
    site_key: str,
    feed_url: str,
    selectors: dict[str, Any],
    scraper: "EthicalScraper | PlaywrightScraper",
) -> None:
    """Download a partner's XML feed (Kyero v3) and persist every listing in it. Nothing is crawled.

    Listings the feed no longer contains are soft-deleted afterwards, which is how a sold or
    withdrawn property leaves the marketplace. Entries outside ``selectors["feed_district_codes"]``
    and entries whose headline says reserved/sold are skipped, so they never enter and any copy
    already stored is retired. A feed that cannot be read, or that yields nothing, fails the job
    without touching what is stored.
    """
    logger.info("Feed mode — fetching: %s", feed_url)
    owned_scraper = not isinstance(scraper, EthicalScraper)
    feed_scraper: EthicalScraper = (
        scraper  # type: ignore[assignment]
        if isinstance(scraper, EthicalScraper)
        else EthicalScraper(user_agent=settings.default_user_agent, extra_headers=scraper.extra_headers)
    )
    try:
        try:
            response = await asyncio.to_thread(feed_scraper.get, feed_url)
            if not response:
                raise FeedError("download failed (blocked by robots.txt, rate limit or HTTP error)")
            entries = parse_kyero_feed(response.content)
        except FeedError as exc:
            logger.error("Feed %s unusable: %s", feed_url, exc)
            await _fail_job(db, job, f"Feed fetch failed: {exc}")
            return

        in_scope, outside = select_districts(entries, selectors.get("feed_district_codes") or [])
        if outside:
            job.add_log("info", f"{outside} feed listing(s) outside the configured districts were ignored")
        if not in_scope:
            await _fail_job(db, job, f"Feed has no usable listings ({len(entries)} read, {outside} outside the districts)")
            return

        job.update_progress(pages_visited=1, listings_found=len(in_scope), listings_scraped=0, errors=0)
        job.touch_heartbeat()
        await db.commit()

        listings_scraped = errors = warnings = new_count = updated_count = 0
        discovered: set[str] = set()
        job_cancelled = False
        for entry in in_scope:
            if await _check_job_cancelled(db, job_id):
                logger.info("Job %s was cancelled", job_id)
                job_cancelled = True
                break
            link = entry.get("url") or ""
            if not link:
                warnings += 1
                job.add_log("warning", f"Feed entry {entry.get('property_id')} has no URL — skipped")
                continue
            job.add_url("found", link)

            if entry.get("is_sold"):
                # Reserved / sold: never enters, and any copy already stored is retired now so the
                # history records the right reason (it also stays out of `discovered`).
                job.add_log("info", "Listing marked as reserved/sold in the feed — skipped", link)
                _bump(job, "skipped_sold")
                existing = await ListingRepository.get_by_source_url(db, link)
                if existing and await ListingRepository.mark_removed(
                    db, existing, reason=REASON_SOLD, scrape_job_id=UUID(job_id)
                ):
                    _bump(job, "removed_listings")
                job.touch_heartbeat()
                await db.commit()
                continue
            discovered.add(link)  # present in the feed even if processing it fails below

            try:
                property_schema = normalize_partner_payload(entry, site_key)
                if is_junk_listing(property_schema):
                    warnings += 1
                    job.add_log("warning", "Feed entry has no real title/type/price — skipped", link)
                    continue
                outcome = await _persist_listing(db, job_id, property_schema, site_key)
                if outcome != OUTCOME_NEW:
                    _bump(job, f"{outcome}_listings")
                job.add_url("scraped", link)
                listings_scraped += 1
                new_count += int(outcome == OUTCOME_NEW)
                updated_count += int(outcome != OUTCOME_NEW)
            except Exception as exc:
                logger.exception("Error processing feed entry %s", link)
                await db.rollback()
                await db.refresh(job)
                errors += 1
                job.add_url("failed", link)
                job.add_log("error", f"Error processing feed entry: {type(exc).__name__}: {exc}", link)
            job.update_progress(
                pages_visited=1,
                listings_found=len(in_scope),
                listings_scraped=listings_scraped,
                errors=errors,
                warnings=warnings,
                new_listings=new_count,
                updated_listings=updated_count,
            )
            job.touch_heartbeat()
            await db.commit()

        deleted_count = 0
        if job_cancelled:
            job.add_log("info", "Auto-delete skipped: job was cancelled before the feed was processed")
        else:
            deleted_count = await _remove_missing_listings(
                db=db,
                job=job,
                site_key=site_key,
                discovered_urls=discovered,
                min_discovered=int(selectors.get("feed_min_listings") or 10),
            )
        job.update_progress(
            pages_visited=1,
            listings_found=len(in_scope),
            listings_scraped=listings_scraped,
            errors=errors,
            warnings=warnings,
            new_listings=new_count,
            updated_listings=updated_count,
            deleted_listings=deleted_count,
        )
        await db.commit()
        await _complete_job(db, job)
    finally:
        if owned_scraper:
            feed_scraper.close()


def _bump(job: ScrapeJob, counter: str, by: int = 1) -> None:
    """Add to one of the job's progress counters.

    The callers' ``update_progress`` calls merge into the progress dict, so counters kept
    this way survive them. Counted next to the write they describe, so a rolled-back
    listing takes its count with it.

    - ``changed_listings`` / ``unchanged_listings`` / ``reactivated_listings``: what happened to a
      listing already stored (``new_listings`` is kept by the crawl loops).
    - ``removed_listings``: active listings this run retired, for any reason (gone from the
      site, 404/410, marked sold, URL changed).
    - ``skipped_sold``: pages ignored because the source marks them sold/rented, whether
      detected now or remembered from an earlier run.
    """
    current = int((job.progress or {}).get(counter, 0) or 0)
    job.update_progress(**{counter: current + by})


async def _process_listing_url(
    db: AsyncSession,
    job: ScrapeJob,
    job_id: str,
    site_key: str,
    scraper: "EthicalScraper | PlaywrightScraper",
    link: str,
    full_selectors: dict[str, Any],
    extraction_mode: str,
) -> tuple[bool, bool, bool, bool]:
    """Fetch, parse e persist um único URL de listing.

    Returns (scraped, errored, warned, is_new):
    - scraped=True  → listing persistido com sucesso.
    - errored=True  → excepção durante o processamento (parsing, DB, etc.).
    - warned=True   → HTML não disponível (fetch devolveu None — 404, timeout, bloqueio).

    Listings detetados como vendidos/reservados são ignorados (skip) e, se já
    existirem na DB de uma scrape anterior, são removidos.

    O caller é responsável por chamar job.update_progress() com os contadores actualizados.
    """
    try:
        # ── Skip URLs já confirmados como vendidos/reservados recentemente ──
        # Alguns sitemaps de parceiros nunca removem anúncios vendidos, pelo
        # que o mesmo URL morto voltaria a pagar o custo completo de fetch
        # (delay ético + render JS) em todos os scrapes seguintes.
        if await SoldListingRepository.is_recently_confirmed_sold(db, link, SOLD_URL_CACHE_TTL_DAYS):
            logger.info("Skipping recently-confirmed-sold URL (cached): %s", link)
            job.add_log("info", "Listing marked as sold/reserved — skipped (cached)", link)
            _bump(job, "skipped_sold")
            job.touch_heartbeat()
            await db.commit()
            return False, False, False, False
        # ─────────────────────────────────────────────────────────────────

        detail_html = await _fetch_html(scraper, link)
        if not detail_html and getattr(scraper, "last_status", None) in GONE_STATUSES:
            # 404/410: the ad was taken down at the source. Flag the stored
            # listing (if any) instead of treating this as a fetch failure, and
            # remember the URL so the next crawls don't pay to re-fetch it.
            existing = await ListingRepository.get_by_source_url(db, link)
            if existing and await ListingRepository.mark_removed(
                db, existing, reason=REASON_GONE, scrape_job_id=UUID(job_id)
            ):
                logger.info("Listing gone at source (HTTP %s) — marked removed: %s", scraper.last_status, link)
                _bump(job, "removed_listings")
            job.add_log("info", f"Listing gone at source (HTTP {scraper.last_status}) — skipped", link)
            await SoldListingRepository.mark_sold(db, site_key, link)
            job.touch_heartbeat()
            await db.commit()
            return False, False, False, False
        if not detail_html:
            job.add_url("failed", link)
            job.add_log("warning", "Failed to fetch listing page", link)
            job.touch_heartbeat()
            await db.commit()
            return False, False, True, False

        raw_data = parse_listing_page(detail_html, link, full_selectors, extraction_mode)
        # ── Skip listings vendidos/reservados ──────────────────────────────
        if raw_data.get("is_sold"):
            reason = raw_data.get("sold_reason") or "keyword"
            logger.info("Listing detected as sold/reserved (%s) — skipping: %s", reason, link)
            job.add_log("info", f"Listing marked as sold/reserved ({reason}) — skipped", link)
            _bump(job, "skipped_sold")

            existing = await ListingRepository.get_by_source_url(db, link)
            if existing and await ListingRepository.mark_removed(
                db, existing, reason=REASON_SOLD, scrape_job_id=UUID(job_id)
            ):
                logger.info("Marked existing listing removed (now sold): %s", link)
                _bump(job, "removed_listings")

            await SoldListingRepository.mark_sold(db, site_key, link)

            job.touch_heartbeat()
            await db.commit()
            return False, False, False, False
        # ─────────────────────────────────────────────────────────────────

        # Listing is active — if it was previously cached as sold (relisted
        # after being taken off the market), drop the stale cache entry.
        await SoldListingRepository.unmark_sold(db, link)

        property_schema = normalize_partner_payload(raw_data, site_key)

        # Checked against the normalized schema, not raw_data — some partners
        # derive these fields purely in the mapper (URL parsing, fixed
        # constants) rather than via an HTML selector, so they'd never appear
        # in raw_data even when correctly populated in the final schema.
        if is_junk_listing(property_schema):
            # A shell page (error page, empty template) — never store it, and
            # never let it overwrite a good record from an earlier scrape.
            logger.warning("Skipping junk page (no real title/type/price): %s", link)
            job.add_log("warning", "Page has no listing data (numeric/empty title, no type, no price) — skipped", link)
            job.add_url("failed", link)
            job.touch_heartbeat()
            await db.commit()
            return False, False, True, False

        missing_fields = missing_critical_schema_fields(property_schema)
        if missing_fields:
            job.add_log(
                "warning",
                f"Critical parser fields missing: {', '.join(missing_fields)}",
                link,
            )

        outcome = await _persist_listing(db, job_id, property_schema, site_key)
        if outcome != OUTCOME_NEW:
            _bump(job, f"{outcome}_listings")
        job.add_url("scraped", link)
        job.touch_heartbeat()
        await db.commit()
        return True, False, False, outcome == OUTCOME_NEW

    except Exception as e:
        logger.exception("Error processing listing %s", link)
    
        await db.rollback()
        await db.refresh(job)
    
        job.add_url("failed", link)
        job.add_log(
            "error",
            f"Error processing listing: {type(e).__name__}: {e}",
            link,
        )
    
        job.touch_heartbeat()
        await db.commit()
    
        return False, True, False, False


async def _check_job_cancelled(db: AsyncSession, job_id: str) -> bool:
    """Lightweight check: only fetches status + cancel fields."""
    result = await db.execute(
        select(ScrapeJob.status, ScrapeJob.cancel_requested_at).where(ScrapeJob.id == UUID(job_id))
    )
    row = result.one_or_none()
    if row is None:
        return False
    status, cancel_requested_at = row
    return status == "cancelled" or cancel_requested_at is not None


async def _persist_listing(db: AsyncSession, job_id: str, schema, site_key: str) -> str:
    """Persist a listing atomically, using PostgreSQL upsert when possible.

    Returns what happened: ``new``, ``changed``, ``unchanged`` or ``reactivated``.
    """
    listing_data = schema_to_listing_dict(schema, scrape_job_id=UUID(job_id))
    source_url = listing_data.get("source_url")

    # SQLAlchemy 2.x: inspect engine dialect via the session's bind
    try:
        dialect_name = db.get_bind().dialect.name
    except Exception:
        dialect_name = engine.dialect.name

    if source_url and dialect_name == "postgresql":
        return await _persist_listing_with_postgres_upsert(db, job_id, schema, listing_data)

    return await _persist_listing_legacy(db, job_id, schema, listing_data)


def _record_new(db: AsyncSession, job_id: str, listing_id: UUID, listing_data: dict[str, Any]) -> None:
    db.add(ListingChange(
        listing_id=listing_id,
        source_partner=listing_data.get("source_partner"),
        scrape_job_id=UUID(job_id),
        change_type=CHANGE_NEW,
    ))


def _hash_for_new(listing_data: dict[str, Any], schema) -> str:
    return compute_content_hash(listing_data, [str(m.url) for m in (getattr(schema, "media", None) or [])])


def _merged_content(existing: Listing, listing_data: dict[str, Any]) -> dict[str, Any]:
    """Content the row would hold after this scrape: new non-None values win.

    Mirrors the overwrite rule of the update loop (None never erases a stored
    value, except the amenity flags), so the hash reflects the *effective* state
    and a flaky extraction that drops a field does not register as a change.
    """
    merged = {f: getattr(existing, f) for f in CONTENT_FIELDS}
    for field, value in listing_data.items():
        if field in CONTENT_FIELDS and (value is not None or field in _FEATURE_FLAG_FIELDS):
            merged[field] = value
    return merged


async def _stored_media_urls(db: AsyncSession, listing_id: UUID) -> list[str]:
    rows = await db.execute(
        select(MediaAsset.url)
        .where(MediaAsset.listing_id == listing_id)
        .order_by(MediaAsset.position.asc().nulls_last(), MediaAsset.created_at.asc())
    )
    return list(rows.scalars().all())


async def _update_existing_listing(
    db: AsyncSession,
    job_id: str,
    existing: Listing,
    schema,
    listing_data: dict[str, Any],
) -> str:
    """Apply a re-scrape to a stored listing, moving ``updated_at`` only on real change.

    Every visit records ``last_seen_at``/``scrape_job_id``. ``updated_at`` (which
    the API exposes and the WordPress sync keys on) only moves when the content
    hash changes or the listing comes back from ``removed``.
    """
    source_url = listing_data.get("source_url")
    now = datetime.now(timezone.utc)
    new_media_urls = [str(m.url) for m in (getattr(schema, "media", None) or [])]

    merged = _merged_content(existing, listing_data)
    new_hash = compute_content_hash(merged, new_media_urls)
    # The "before" hash is recomputed from the stored row rather than read from
    # content_hash: other writers (PATCH, AI enrichment, rows predating the
    # column) change content without refreshing it, and trusting a stale hash
    # would hide a scrape that reverts their edit. One small SELECT per visit.
    old_media_urls = await _stored_media_urls(db, existing.id)
    old_hash = compute_content_hash({f: getattr(existing, f) for f in CONTENT_FIELDS}, old_media_urls)
    reactivated = existing.status != STATUS_ACTIVE

    if new_hash == old_hash and not reactivated:
        # Core UPDATE with an explicit updated_at: the column's onupdate would
        # otherwise bump it for any write to the row.
        await db.execute(
            update(Listing)
            .where(Listing.id == existing.id)
            .values(
                last_seen_at=now,
                scrape_job_id=UUID(job_id),
                content_hash=new_hash,
                updated_at=Listing.updated_at,
            )
            .execution_options(synchronize_session=False)
        )
        await _replace_media_assets(db, existing.id, schema)
        logger.debug("Listing unchanged: %s", source_url)
        return OUTCOME_UNCHANGED

    # Taken before the row is overwritten below.
    changes = diff_content(
        {f: getattr(existing, f) for f in CONTENT_FIELDS}, merged, old_media_urls, new_media_urls
    )

    new_price = listing_data.get("price_amount")
    if (
        new_price is not None
        and existing.price_amount is not None
        and existing.price_amount != new_price
    ):
        db.add(
            PriceHistory(
                listing_id=existing.id,
                price_amount=existing.price_amount,
                price_currency=existing.price_currency or "EUR",
            )
        )
        logger.info("Price change for %s: %s → %s", source_url, existing.price_amount, new_price)

    if reactivated:
        logger.info("Reactivating previously removed listing: %s", source_url)
        existing.status = STATUS_ACTIVE
        existing.removed_at = None

    logger.info("Updating existing listing: %s", source_url)
    for field, value in listing_data.items():
        if field == "scrape_job_id":
            continue
        if value is not None or field in _FEATURE_FLAG_FIELDS:
            setattr(existing, field, value)

    existing.content_hash = new_hash
    existing.updated_at = now
    existing.last_seen_at = now
    existing.scrape_job_id = UUID(job_id)

    await _replace_media_assets(db, existing.id, schema)
    outcome = OUTCOME_REACTIVATED if reactivated else OUTCOME_CHANGED
    db.add(ListingChange(
        listing_id=existing.id,
        source_partner=existing.source_partner,
        scrape_job_id=UUID(job_id),
        change_type=outcome,
        changes=changes or None,
    ))
    return outcome


async def _persist_listing_with_postgres_upsert(
    db: AsyncSession,
    job_id: str,
    schema,
    listing_data: dict[str, Any],
) -> str:
    """Persist a listing with lock-aware PostgreSQL conflict handling."""
    source_url = listing_data["source_url"]
    existing = (
        await db.execute(
            select(Listing)
            .where(Listing.source_url == source_url)
            .with_for_update()
        )
    ).scalar_one_or_none()

    if existing is None:
        inserted_id = (
            await db.execute(
                pg_insert(Listing)
                .values(**listing_data, content_hash=_hash_for_new(listing_data, schema))
                .on_conflict_do_nothing(index_elements=[Listing.source_url])
                .returning(Listing.id)
            )
        ).scalar_one_or_none()

        if inserted_id is not None:
            await _replace_media_assets(db, inserted_id, schema)
            _record_new(db, job_id, inserted_id, listing_data)

            return OUTCOME_NEW

        logger.info("Listing insert raced for %s; reloading winner", source_url)
        existing = (
            await db.execute(
                select(Listing)
                .where(Listing.source_url == source_url)
                .with_for_update()
            )
        ).scalar_one_or_none()

    if existing is None:
        raise RuntimeError(f"Failed to resolve listing persistence target for {source_url}")

    return await _update_existing_listing(db, job_id, existing, schema, listing_data)


async def _persist_listing_legacy(
    db: AsyncSession,
    job_id: str,
    schema,
    listing_data: dict[str, Any],
) -> str:
    """Fallback persistence path for non-PostgreSQL environments."""
    existing = None
    if listing_data.get("source_url"):
        result = await db.execute(
            select(Listing).where(Listing.source_url == listing_data["source_url"])
        )
        existing = result.scalar_one_or_none()

    if existing:
        return await _update_existing_listing(db, job_id, existing, schema, listing_data)

    else:
        listing = Listing(**listing_data, content_hash=_hash_for_new(listing_data, schema))
        db.add(listing)
        await db.flush()  # Flush necessari per obtenir l'ID abans d'afegir fitxers multimèdia

        await _replace_media_assets(db, listing.id, schema)
        _record_new(db, job_id, listing.id, listing_data)
        return OUTCOME_NEW


def _media_rows(schema) -> list[dict[str, Any]]:
    """The schema's gallery as plain dicts, in display order."""
    media_list = getattr(schema, "media", None) or []
    return [
        {
            "url": str(m.url),
            "alt_text": getattr(m, "alt_text", None),
            "type": getattr(m, "type", None) or "photo",
            "position": m.position if getattr(m, "position", None) is not None else i,
            "width": getattr(m, "width", None),
            "height": getattr(m, "height", None),
        }
        for i, m in enumerate(media_list)
    ]


async def _replace_media_assets(db: AsyncSession, listing_id: UUID, schema) -> None:
    """Make the stored gallery match the schema's, touching the table only if it differs."""
    wanted = _media_rows(schema)
    stored = (
        await db.execute(
            select(MediaAsset)
            .where(MediaAsset.listing_id == listing_id)
            .order_by(MediaAsset.position.asc().nulls_last(), MediaAsset.created_at.asc())
        )
    ).scalars().all()
    current = [
        {k: getattr(a, k) for k in ("url", "alt_text", "type", "position", "width", "height")}
        for a in stored
    ]
    if current == wanted:
        return

    await db.execute(delete(MediaAsset).where(MediaAsset.listing_id == listing_id))
    for row in wanted:
        db.add(MediaAsset(listing_id=listing_id, **row))
    await db.flush()
    logger.info("Stored %d media assets for listing %s (was %d)", len(wanted), listing_id, len(current))


def _listing_id_from_url(url: str, pattern: re.Pattern[str]) -> str | None:
    match = pattern.search(url)
    return match.group(1) if match else None


async def _remove_superseded_duplicates(
    db: AsyncSession,
    job: ScrapeJob,
    site_key: str,
    discovered_urls: set[str],
    listing_id_pattern: str | None,
) -> int:
    """Soft-delete active listings whose URL changed but whose property id is still on the site.

    Some partners (MySquare) put a slug in the URL that changes whenever the ad's title is edited,
    while the trailing id stays stable and the site redirects any old slug to the new one. Since
    the stored ``source_url`` is the key, every rename left a second active row for the same
    property. A site opts in with ``selectors.listing_id_pattern`` — a regex whose first group is
    the property id (e.g. ``_([0-9]+)/?$``). An active listing that was *not* discovered this crawl
    but whose id *was* discovered under another URL is a stale duplicate and is removed.
    Listings whose id is absent from the crawl, or whose new URL failed this run, are left alone.
    """
    if not listing_id_pattern:
        return 0
    try:
        pattern = re.compile(listing_id_pattern)
    except re.error:
        logger.warning("Job %s: invalid listing_id_pattern for site %s — duplicate cleanup skipped", job.id, site_key)
        return 0
    if pattern.groups < 1:
        logger.warning("Job %s: listing_id_pattern for site %s has no capture group — skipped", job.id, site_key)
        return 0

    # A URL that failed to fetch/parse this run proves nothing about its property, so keep the old twin.
    failed = set((job.urls or {}).get("failed", []))
    discovered_ids = {i for i in (_listing_id_from_url(u, pattern) for u in discovered_urls - failed) if i}
    if not discovered_ids:
        return 0

    rows = (
        await db.execute(
            select(Listing.id, Listing.source_url).where(
                Listing.source_partner == site_key,
                Listing.status == STATUS_ACTIVE,
                Listing.source_url.notin_(discovered_urls),
            )
        )
    ).all()
    stale_ids = [
        row.id for row in rows if _listing_id_from_url(row.source_url, pattern) in discovered_ids
    ]
    if not stale_ids:
        return 0

    await db.execute(
        update(Listing)
        .where(Listing.id.in_(stale_ids))
        .values(status=STATUS_REMOVED, removed_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    ListingRepository.record_removals(db, stale_ids, site_key, reason=REASON_URL_CHANGED, scrape_job_id=job.id)
    logger.info("Job %s: removed %d duplicate listings (URL changed) for partner '%s'", job.id, len(stale_ids), site_key)
    job.add_log("info", f"Marked {len(stale_ids)} duplicate listings removed (same property id, URL changed)")
    return len(stale_ids)


async def _remove_missing_listings(
    db: AsyncSession,
    job: ScrapeJob,
    site_key: str,
    discovered_urls: set[str],
    *,
    min_discovered: int = 10,
    max_delete_ratio: float = 0.40,
    listing_id_pattern: str | None = None,
) -> int:
    """Soft-delete (status=removed) active listings of this partner not seen in this crawl.

    Rows are kept so history survives and the listing is reactivated if it
    reappears; list endpoints hide them by default.

    Safeguards:
    - Aborts if discovered_urls is suspiciously small (failed crawl).
    - Aborts if the removal ratio exceeds max_delete_ratio (site restructure / bug).

    Before that check, listings whose URL changed (same property id, new slug) are retired
    as duplicates — see ``_remove_superseded_duplicates`` — so they neither linger as ghost
    rows nor count against the ratio.
    """
    if len(discovered_urls) < min_discovered:
        logger.warning(
            "Job %s: skipping removal — only %d URLs discovered (min: %d)",
            job.id, len(discovered_urls), min_discovered,
        )
        job.add_log(
            "warning",
            f"Auto-remove skipped: only {len(discovered_urls)} URLs discovered (min: {min_discovered})",
        )
        job.update_progress(removal_blocked=True)
        return 0

    superseded = await _remove_superseded_duplicates(db, job, site_key, discovered_urls, listing_id_pattern)

    total_active = await db.scalar(
        select(func.count()).where(Listing.source_partner == site_key, Listing.status == STATUS_ACTIVE)
    )

    if total_active and total_active > 0:
        to_remove_count = await db.scalar(
            select(func.count()).where(
                Listing.source_partner == site_key,
                Listing.status == STATUS_ACTIVE,
                Listing.source_url.notin_(discovered_urls),
            )
        )
        ratio = (to_remove_count or 0) / total_active
        if ratio > max_delete_ratio:
            logger.error(
                "Job %s: skipping removal — would remove %d/%d listings (%.0f%% > limit %.0f%%)",
                job.id, to_remove_count, total_active, ratio * 100, max_delete_ratio * 100,
            )
            job.add_log(
                "warning",
                f"Auto-remove skipped: {to_remove_count}/{total_active} listings would be removed "
                f"({ratio:.0%} exceeds {max_delete_ratio:.0%} safety limit)",
            )
            job.update_progress(removal_blocked=True)
            _bump(job, "removed_listings", superseded)
            return superseded

    removed_count = await ListingRepository.mark_missing_removed(
        db, site_key, discovered_urls, scrape_job_id=job.id
    )

    if removed_count:
        logger.info(
            "Job %s: marked %d stale listings removed for partner '%s'",
            job.id, removed_count, site_key,
        )
        job.add_log(
            "info",
            f"Marked {removed_count} listings removed (no longer present on site)",
        )

    _bump(job, "removed_listings", removed_count + superseded)
    return removed_count + superseded


async def _complete_job(db: AsyncSession, job: ScrapeJob) -> None:
    """Marca o job como completo."""
    if job and job.status == "running":
        if job.cancel_requested_at is not None:
            job.mark_cancelled()
            await record_event(db, job.id, "cancelled", "Scrape job cancelled")
            logger.info("Job %s cancelled successfully", job.id)
        else:
            await _update_site_confidence_scores(db, job.site_key, job.id)
            job.mark_completed()
            await record_event(db, job.id, "completed", "Scrape job completed", data=job.progress)
            logger.info("Job %s completed successfully", job.id)
            await send_job_notification(
                site_key=job.site_key,
                job_id=str(job.id),
                status="completed",
                progress=job.progress,
                started_at=job.started_at,
                finished_at=job.completed_at,
                start_url=job.start_url,
                warnings_count=(job.progress or {}).get("warnings", 0),
            )
        await db.commit()


async def _update_site_confidence_scores(db: AsyncSession, site_key: str, job_uuid: UUID) -> None:
    """Persist field extraction confidence back to the site configuration."""
    site = (
        await db.execute(select(SiteConfig).where(SiteConfig.key == site_key))
    ).scalar_one_or_none()
    if site is None:
        return

    listings = (
        await db.execute(
            select(Listing)
            .where(Listing.scrape_job_id == job_uuid)
            .options(selectinload(Listing.media_assets))
        )
    ).scalars().all()
    scores = calculate_confidence(listings, not_applicable_fields=site.confidence_not_applicable_fields)

    # Store field scores + metadata in the same JSON column.
    # _meta is stripped out in SiteConfigRead and exposed as confidence_meta.
    site.confidence_scores = {
        **scores,
        "_meta": {
            "job_id": str(job_uuid),
            "sample_count": len(listings),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    # flag_modified is required for SQLAlchemy to detect JSON column changes
    # even on full reassignment (avoids silent no-op commits).
    flag_modified(site, "confidence_scores")
    log_low_confidence_scores(site_key, scores)


async def _fail_job(db: AsyncSession, job: ScrapeJob, error: str) -> None:
    """Marca o job como falhado."""
    await db.rollback()
    if job:
        await db.refresh(job)
        if job.status == "running":
            job.mark_failed(error)
            await record_event(db, job.id, "failed", error, level="error")
            await db.commit()
            logger.error("Job %s failed: %s", job.id, error)
            await send_job_notification(
                site_key=job.site_key,
                job_id=str(job.id),
                status="failed",
                progress=job.progress,
                error_message=error,
                started_at=job.started_at,
                finished_at=job.completed_at,
                start_url=job.start_url,
                warnings_count=(job.progress or {}).get("warnings", 0),
            )
