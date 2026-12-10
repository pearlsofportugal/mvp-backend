"""What a scrape run reports: how many listings were new, changed, unchanged, removed or came back."""
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.lifecycle import STATUS_ACTIVE
from app.models.listing_model import Listing
from app.models.scrape_job_model import ScrapeJob
from app.schemas.property_schema import Money, PropertySchema
from app.schemas.scrape_job_schema import JobProgress
from app.services import scraper_service

SITE = "pearls"
URLS = [f"https://agency.pt/imovel/{i}" for i in range(12)]


def _schema(url: str, price: int = 100_000) -> PropertySchema:
    return PropertySchema(
        source_partner=SITE,
        source_url=url,
        title=f"Apartamento T2 {url.rsplit('/', 1)[-1]}",
        property_type="Apartamento",
        price=Money(amount=price, currency="EUR"),
    )


async def _crawl(db, urls: list[str], prices: dict[str, int] | None = None) -> ScrapeJob:
    """One full sitemap run over ``urls`` against the real database layer; only the web is faked."""
    prices = prices or {}
    job = ScrapeJob(site_key=SITE, start_url="https://agency.pt/sitemap.xml", attempt_count=0)
    job.mark_running()
    db.add(job)
    await db.commit()

    with ExitStack() as stack:
        for target, replacement in (
            ("fetch_sitemap_urls", lambda *a: urls),
            ("_fetch_html", AsyncMock(side_effect=lambda scraper, url, **kw: url)),
            ("parse_listing_page", lambda html, url, *a: {"url": url}),
            ("normalize_partner_payload", lambda raw, key: _schema(raw["url"], prices.get(raw["url"], 100_000))),
            ("_complete_job", AsyncMock()),
        ):
            stack.enter_context(patch.object(scraper_service, target, replacement))
        await scraper_service._run_sitemap_scrape(
            db, job, str(job.id), SITE, job.start_url, {}, "direct", None,
            MagicMock(spec=scraper_service.EthicalScraper),
        )
    return job


def _counts(job: ScrapeJob) -> dict[str, int]:
    keys = ("new_listings", "changed_listings", "unchanged_listings", "reactivated_listings", "removed_listings")
    return {k.removesuffix("_listings"): job.progress[k] for k in keys}


async def test_three_runs_report_what_came_in_changed_and_left(db_session):
    first = await _crawl(db_session, URLS)
    assert _counts(first) == {"new": 12, "changed": 0, "unchanged": 0, "reactivated": 0, "removed": 0}

    # one price changes and one ad disappears from the site
    second = await _crawl(db_session, URLS[:-1], prices={URLS[0]: 90_000})
    assert _counts(second) == {"new": 0, "changed": 1, "unchanged": 10, "reactivated": 0, "removed": 1}
    assert second.progress["removal_blocked"] is False

    # the missing ad comes back
    third = await _crawl(db_session, URLS, prices={URLS[0]: 90_000})
    assert _counts(third) == {"new": 0, "changed": 0, "unchanged": 11, "reactivated": 1, "removed": 0}


async def test_a_run_that_would_remove_too_much_says_it_held_back(db_session):
    await _crawl(db_session, URLS)
    extra = [f"https://agency.pt/outro/{i}" for i in range(10)]  # none of the stored ads

    job = await _crawl(db_session, extra)

    assert job.progress["removal_blocked"] is True
    assert job.progress["removed_listings"] == 0
    assert job.progress["new_listings"] == 10


async def test_too_few_urls_also_holds_removal_back(db_session):
    job = await _crawl(db_session, URLS[:3])
    assert job.progress["removal_blocked"] is True


def _single_page(existing: Listing, html: str | None, last_status: int, raw: dict):
    job = ScrapeJob(site_key=SITE, attempt_count=0)
    job.mark_running()
    sold_repo = SimpleNamespace(
        is_recently_confirmed_sold=AsyncMock(return_value=False), mark_sold=AsyncMock(), unmark_sold=AsyncMock()
    )

    db = AsyncMock()
    db.add = MagicMock()  # Session.add is synchronous

    async def run():
        with patch.object(scraper_service, "_fetch_html", AsyncMock(return_value=html)), \
                patch.object(scraper_service, "SoldListingRepository", sold_repo), \
                patch.object(scraper_service.ListingRepository, "get_by_source_url", AsyncMock(return_value=existing)), \
                patch.object(scraper_service, "parse_listing_page", lambda *a: raw):
            await scraper_service._process_listing_url(
                db, job, "00000000-0000-0000-0000-000000000001", SITE,
                SimpleNamespace(last_status=last_status), URLS[0], {}, "direct",
            )
        return job

    return run()


async def test_a_page_that_returns_404_counts_as_removed_once():
    existing = Listing(source_partner=SITE, source_url=URLS[0], title="T2", status=STATUS_ACTIVE)
    assert (await _single_page(existing, None, 404, {})).progress["removed_listings"] == 1
    # already removed by then: a second sighting is not a second removal
    assert (await _single_page(existing, None, 404, {})).progress["removed_listings"] == 0


async def test_a_stored_ad_that_turns_up_sold_counts_as_removed():
    existing = Listing(source_partner=SITE, source_url=URLS[0], title="T2", status=STATUS_ACTIVE)
    job = await _single_page(existing, "<html>", 200, {"is_sold": True})
    assert (job.progress["removed_listings"], job.progress["skipped_sold"]) == (1, 1)


async def test_a_sold_ad_never_stored_is_not_a_removal():
    job = await _single_page(None, "<html>", 200, {"is_sold": True})
    assert (job.progress["removed_listings"], job.progress["skipped_sold"]) == (0, 1)


def test_the_api_returns_the_breakdown():
    job = ScrapeJob(site_key=SITE, attempt_count=0)
    job.mark_running()
    job.update_progress(new_listings=3, changed_listings=2, removed_listings=1, removal_blocked=True)

    progress = JobProgress.model_validate(job.progress)

    assert (progress.new_listings, progress.changed_listings, progress.removed_listings) == (3, 2, 1)
    assert progress.unchanged_listings == 0 and progress.removal_blocked is True


def test_jobs_from_before_the_breakdown_report_unknown_not_zero():
    progress = JobProgress.model_validate(
        {"pages_visited": 1, "listings_found": 5, "listings_scraped": 5, "errors": 0, "new_listings": 5}
    )
    assert progress.changed_listings is None and progress.removed_listings is None
    assert progress.removal_blocked is None
