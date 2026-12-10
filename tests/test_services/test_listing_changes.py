"""The change history: which listings each scrape added, changed, brought back or removed."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from sqlalchemy import select

from app.models.listing_change_model import ListingChange
from app.models.listing_model import Listing
from app.models.scrape_job_model import ScrapeJob
from app.repositories.listings_repository import ListingRepository
from app.schemas.property_schema import MediaAsset as MediaSchema, Money, PropertySchema
from app.services import scraper_service
from app.services.listing_change_service import list_changes
from app.utils.content_hash import compute_content_hash
from app.utils.listing_diff import diff_content

SITE = "pearls"
URLS = [f"https://agency.pt/imovel/{i}" for i in range(12)]


def _schema(url: str, price: int = 100_000, photos: int = 1) -> PropertySchema:
    return PropertySchema(
        source_partner=SITE,
        source_url=url,
        title=f"Apartamento T2 {url.rsplit('/', 1)[-1]}",
        property_type="Apartamento",
        price=Money(amount=price, currency="EUR"),
        media=[MediaSchema(url=f"{url}/foto{n}.jpg", type="photo", position=n) for n in range(photos)],
    )


async def _crawl(db, urls: list[str], **per_url) -> ScrapeJob:
    """One sitemap run against the real database layer; only the web is faked."""
    job = ScrapeJob(site_key=SITE, start_url="https://agency.pt/sitemap.xml", attempt_count=0)
    job.mark_running()
    db.add(job)
    await db.commit()
    overrides = per_url.get("overrides", {})
    with ExitStack() as stack:
        for target, replacement in (
            ("fetch_sitemap_urls", lambda *a: urls),
            ("_fetch_html", AsyncMock(side_effect=lambda scraper, url, **kw: url)),
            ("parse_listing_page", lambda html, url, *a: {"url": url}),
            ("normalize_partner_payload", lambda raw, key: _schema(raw["url"], **overrides.get(raw["url"], {}))),
            ("_complete_job", AsyncMock()),
        ):
            stack.enter_context(patch.object(scraper_service, target, replacement))
        await scraper_service._run_sitemap_scrape(
            db, job, str(job.id), SITE, job.start_url, {}, "direct", None,
            MagicMock(spec=scraper_service.EthicalScraper),
        )
    await db.commit()
    return job


async def _history(db, job: ScrapeJob):
    items, _ = await list_changes(db, scrape_job_id=job.id, page_size=200)
    return {(item.change_type, item.source_url): item.changes for item in items}


async def test_each_run_records_which_listings_moved_and_how(db_session):
    first = await _crawl(db_session, URLS)
    assert sorted(await _history(db_session, first)) == sorted(("new", url) for url in URLS)

    # one price drops and gains a photo, one ad disappears; the other ten are untouched
    second = await _crawl(db_session, URLS[:-1], overrides={URLS[0]: {"price": 90_000, "photos": 2}})
    history = await _history(db_session, second)
    assert set(history) == {("changed", URLS[0]), ("removed", URLS[-1])}
    changed = history[("changed", URLS[0])]
    assert changed["price_amount"] == {"old": "100000.00", "new": "90000.00"}
    assert changed["media"] == {"added": 1, "removed": 0}
    assert history[("removed", URLS[-1])] == {"reason": "missing"}

    # the missing ad comes back
    third = await _crawl(db_session, URLS, overrides={URLS[0]: {"price": 90_000, "photos": 2}})
    assert set(await _history(db_session, third)) == {("reactivated", URLS[-1])}


async def test_a_removal_is_recorded_once_with_its_reason(db_session):
    listing = Listing(source_partner=SITE, source_url=URLS[0], title="T2")
    db_session.add(listing)
    await db_session.commit()
    job_id = uuid4()

    assert await ListingRepository.mark_removed(db_session, listing, reason="sold", scrape_job_id=job_id)
    assert not await ListingRepository.mark_removed(db_session, listing, reason="gone", scrape_job_id=uuid4())
    await db_session.commit()

    rows = (await db_session.execute(select(ListingChange))).scalars().all()
    assert [(r.change_type, r.changes, r.scrape_job_id, r.source_partner) for r in rows] == [
        ("removed", {"reason": "sold"}, job_id, SITE)
    ]


async def test_filters_and_paging(db_session):
    first = await _crawl(db_session, URLS)
    await _crawl(db_session, URLS, overrides={URLS[3]: {"price": 120_000}})

    changed, meta = await list_changes(db_session, change_type="changed")
    assert [c.source_url for c in changed] == [URLS[3]] and meta.total == 1
    assert changed[0].price_amount == 120_000 and changed[0].title

    page, meta = await list_changes(db_session, scrape_job_id=first.id, page=2, page_size=5)
    assert len(page) == 5 and (meta.total, meta.pages) == (12, 3)

    one, _ = await list_changes(db_session, listing_id=changed[0].listing_id)
    assert [c.change_type for c in one] == ["changed", "new"]  # newest first

    later, meta = await list_changes(db_session, since=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert later == [] and meta.total == 0
    assert (await list_changes(db_session, source_partner="other"))[1].total == 0


async def test_the_endpoint_is_not_swallowed_by_the_listing_id_route(client, db_session):
    job = await _crawl(db_session, URLS)

    response = await client.get(f"/api/v1/listings/changes?scrape_job_id={job.id}&page_size=3")

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["data"]) == 3 and body["meta"]["total"] == 12
    assert body["data"][0]["change_type"] == "new" and body["data"][0]["source_url"] in URLS


async def test_the_endpoint_rejects_an_unknown_change_type(client):
    assert (await client.get("/api/v1/listings/changes?change_type=nope")).status_code == 422


class TestDiff:
    BASE = {"title": "T2 no Porto", "price_amount": 100_000, "price_per_m2": 1000, "description": "Bonito."}

    def test_nothing_changed(self):
        assert diff_content(self.BASE, dict(self.BASE), ["a"], ["a"]) == {}

    def test_noise_the_hash_ignores_is_not_a_change(self):
        noisy = {**self.BASE, "title": "T2  no Porto "}
        assert compute_content_hash(noisy) == compute_content_hash(self.BASE)
        assert diff_content(self.BASE, noisy) == {}

    def test_long_text_is_flagged_without_storing_it(self):
        assert diff_content(self.BASE, {**self.BASE, "description": "Outro texto."}) == {"description": {}}

    def test_derived_price_per_m2_is_left_out_next_to_the_price(self):
        new = {**self.BASE, "price_amount": 90_000, "price_per_m2": 900}
        assert list(diff_content(self.BASE, new)) == ["price_amount"]

    def test_reordered_photos_are_a_change_with_nothing_added(self):
        assert diff_content({}, {}, ["a", "b"], ["b", "a"]) == {"media": {"added": 0, "removed": 0}}
