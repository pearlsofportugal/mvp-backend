"""Kyero feed partners (D31): feed parsing, Madeira filter, reserved listings, and the feed scrape job."""
import json
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.listing_change_model import ListingChange
from app.models.listing_model import Listing
from app.models.scrape_job_model import ScrapeJob
from app.schemas.site_config_schema import SiteConfigCreate
from app.services import feed_service, scraper_service
from app.services.description_cleaner import clean_description
from app.services.ethics_service import EthicalScraper
from app.services.feed_service import FeedError, is_reserved_headline, parse_kyero_feed, select_districts
from app.services.mapper_service import normalize_partner_payload

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = (ROOT / "tests" / "fixtures" / "d31_kyero_sample.xml").read_bytes()
SELECTORS = {"feed_district_codes": ["31", "32"], "feed_min_listings": 1}


@pytest.fixture(scope="module")
def entries() -> dict[str, dict]:
    return {e["property_id"]: e for e in parse_kyero_feed(SAMPLE)}


# ── reading the feed ─────────────────────────────────────────────────────────────────────────────────

def test_every_property_is_read(entries):
    assert set(entries) == {
        "AU_AF_06", "AU_AL_485", "AU_AL_388", "AU_AL_4", "au_sr_01", "AU_AL_600", "AU_AL_351_N", "AU_AL_356",
    }


def test_apartment_entry(entries):
    e = entries["AU_AF_06"]
    assert e["url"] == "https://d31.pt/imoveis/detalhe.php?id=101"
    assert e["title"] == "Apartamento T2 no Monumental Premium"  # first clause of an over-long headline
    assert (e["business_type"], e["price"], e["property_type"]) == ("Venda", "390000 €", "Apartamento")
    assert (e["typology"], e["bedrooms"], e["bathrooms"]) == ("T2", 2, 2)
    assert e["gross_area"] == "95 m²"
    assert e["land_area"] is None, "an apartment's <plot> just repeats its built area"
    assert e["energy_certificate"] == "A"
    assert e["images"] == ["https://d31.pt/imoveis/fotos/101/a.jpg", "https://d31.pt/imoveis/fotos/101/b.jpg"]
    assert e["is_sold"] is False
    assert (e["latitude"], e["longitude"]) == ("32.637546", "-16.946658"), "coordinates come from the Maps link"


def test_plot_entry_has_no_typology_rooms_or_energy_value(entries):
    e = entries["AU_AL_485"]
    assert e["title"] == "Terreno com 1 951 m² em Ribeira Brava"  # the headline is a sentence, so it is synthesised
    assert e["property_type"] == "Terreno"
    assert (e["typology"], e["bedrooms"], e["bathrooms"], e["gross_area"]) == (None, None, None, None)
    assert e["land_area"] == "1951 m²"
    assert e["latitude"] is None, "a maps.app.goo.gl short link carries no coordinates"


def test_rent_pool_parish_and_price_on_request(entries):
    rent = entries["AU_AL_388"]
    assert (rent["business_type"], rent["price"], rent["swimming_pool"]) == ("Arrendamento", "3500 €", "Yes")
    assert rent["land_area"] == "600 m²"
    assert rent["parish"] == "Monte"  # named in the text and a real parish of Funchal
    assert entries["AU_AF_06"]["parish"] is None

    assert entries["AU_AL_4"]["price"] == "Preço sob consulta"
    assert entries["AU_AL_4"]["bathrooms"] is None  # 0 means "not stated"


@pytest.mark.parametrize("headline, reserved", [
    ("RESERVADO - Apartamento T1 em Santana", True),
    ("Vendido: moradia T3 no Funchal", True),
    ("[Reservado] Terreno em Santana", True),
    ("(Vendida) Moradia em Calheta", True),
    ("Arrendado - Loja no Funchal", True),
    ("Apartamento T2 vendido mobilado", False),
    ("Vendido arrendado a um operador de restauração", False),
    ("Terreno junto à Reserva Ecológica", False),
    ("Moradia T3 com reserva de água", False),
])
def test_only_a_reserved_headline_counts(headline, reserved):
    assert is_reserved_headline(headline) is reserved


def test_reserved_flag_in_the_feed(entries):
    assert entries["AU_AL_600"]["is_sold"] is True
    assert entries["AU_AL_351_N"]["is_sold"] is False  # "vendido mobilado" sits in the body


# ── Madeira only ─────────────────────────────────────────────────────────────────────────────────────

def test_only_madeira_and_porto_santo_are_kept(entries):
    kept, dropped = select_districts(entries.values(), ["31", "32"])
    assert dropped == 1
    assert "au_sr_01" not in {e["property_id"] for e in kept}
    assert {"AU_AL_356", "AU_AF_06"} <= {e["property_id"] for e in kept}  # Porto Santo is district 32


def test_without_districts_nothing_is_filtered(entries):
    kept, dropped = select_districts(entries.values(), [])
    assert (len(kept), dropped) == (8, 0)


# ── a feed we cannot trust ───────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content", [
    b"not xml at all",
    b"<root><property></root>",
    b"<html><body>hello</body></html>",
    b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "x"><!ENTITY b "&a;&a;&a;&a;">]><root><kyero/><p>&b;</p></root>',
    b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]><root><kyero/><p>&x;</p></root>',
])
def test_bad_feeds_raise(content):
    with pytest.raises(FeedError):
        parse_kyero_feed(content)


def test_an_oversized_feed_is_refused(monkeypatch):
    monkeypatch.setattr(feed_service, "FEED_MAX_BYTES", 100)
    with pytest.raises(FeedError, match="larger"):
        parse_kyero_feed(SAMPLE)


def test_one_unreadable_entry_does_not_lose_the_feed():
    xml = b"<root><kyero/><property><id>1</id><ref>A</ref><price>1</price></property></root>"
    assert [e["property_id"] for e in parse_kyero_feed(xml)] == ["A"]


# ── normalisation ────────────────────────────────────────────────────────────────────────────────────

def _schema(entries, ref):
    return normalize_partner_payload(entries[ref], "d31")


def test_normalised_apartment(entries):
    s = _schema(entries, "AU_AF_06")
    assert s.source_partner == "d31" and s.partner_id == "AU_AF_06"
    assert (s.business_type, s.property_type, s.typology) == ("sale", "Apartamento", "T2")
    assert (s.address.region, s.address.city) == ("Ilha da Madeira", "Funchal")
    assert (s.district_code, s.county_code) == ("31", "3103")
    assert (s.area_gross_m2, s.area_land_m2, s.area_useful_m2) == (95.0, None, None)
    assert (s.latitude, s.longitude, s.location_precision) == (32.637546, -16.946658, "exact")
    assert s.energy_certificate == "A"
    assert len(s.media) == 2


def test_normalised_rent_plot_and_price_on_request(entries):
    assert _schema(entries, "AU_AL_388").business_type == "rent"
    plot = _schema(entries, "AU_AL_485")
    assert (plot.property_type, plot.area_land_m2, plot.energy_certificate) == ("Terreno", 1951.0, "Exempted")
    assert _schema(entries, "AU_AL_4").price_on_request is True


def test_porto_santo_resolves_to_its_own_district(entries):
    s = _schema(entries, "AU_AL_356")
    assert (s.district_code, s.county_code) == ("32", "3201")


def test_typology_with_extra_room(entries):
    s = _schema(entries, "AU_AL_351_N")
    assert (s.typology, s.typology_extra) == ("T2", "+1")


_NOISE = re.compile(r"967\s?924\s?403|d31\.pt|50\s?%\s?-\s?50\s?%|maps\.app|google\.com/maps|youtube|AMI\s?\d|^\s*Sousa\s*$", re.I | re.M)


@pytest.mark.parametrize("ref", ["AU_AF_06", "AU_AL_485"])
def test_contacts_and_agent_pitch_are_cleaned_out(entries, ref):
    raw = entries[ref]["raw_description"]
    assert _NOISE.search(raw), "the fixture must contain the noise"
    clean = clean_description(raw, "d31") or ""
    assert not _NOISE.search(clean), clean
    assert clean, "the property text itself must survive"


def test_the_property_text_survives_cleaning(entries):
    clean = clean_description(entries["AU_AF_06"]["raw_description"], "d31")
    assert "Cozinha equipada, varanda e lugar de garagem." in clean
    assert "vendido mobilado" in clean


# ── the feed scrape job ──────────────────────────────────────────────────────────────────────────────

class _FeedScraper(EthicalScraper):
    """EthicalScraper whose download returns a canned feed."""

    def __init__(self, content: bytes | None) -> None:  # noqa: D107 — skip the real HTTP client
        self._content = content

    def get(self, url):
        return SimpleNamespace(content=self._content) if self._content is not None else None

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _no_job_emails(monkeypatch):
    """Completing a job sends a notification e-mail; a test run must never reach a real SMTP server."""
    async def _skip(**_kwargs):
        return None
    monkeypatch.setattr(scraper_service, "send_job_notification", _skip)


async def _run(db, content: bytes | None) -> ScrapeJob:
    job = ScrapeJob(id=uuid4(), site_key="d31", start_url="https://d31.pt/feeds/x.xml", max_pages=1, status="running")
    db.add(job)
    await db.commit()
    await scraper_service._run_feed_scrape(
        db=db, job=job, job_id=str(job.id), site_key="d31",
        feed_url=job.start_url, selectors=SELECTORS, scraper=_FeedScraper(content),
    )
    await db.refresh(job)
    return job


async def _statuses(db) -> dict[str, str]:
    rows = (await db.execute(select(Listing).where(Listing.source_partner == "d31"))).scalars().all()
    return {row.source_url.rsplit("=", 1)[-1]: row.status for row in rows}


async def test_feed_job_stores_madeira_listings_and_skips_reserved_and_outside(db_session):
    job = await _run(db_session, SAMPLE)

    assert job.status == "completed"
    # 8 in the feed - 1 outside Madeira (105) - 1 reserved (106)
    assert await _statuses(db_session) == {
        "101": "active", "102": "active", "103": "active", "104": "active", "107": "active", "108": "active",
    }
    assert job.progress["new_listings"] == 6 and job.progress["listings_scraped"] == 6
    assert job.progress.get("skipped_sold") == 1


async def test_a_second_run_updates_in_place_and_retires_what_left_or_got_reserved(db_session):
    await _run(db_session, SAMPLE)

    # 101 leaves the feed; 107 is now announced as reserved; everything else is unchanged.
    changed = SAMPLE.decode("utf-8")
    changed = re.sub(r"<property>\s*<id>101</id>.*?</property>", "", changed, flags=re.S)
    changed = changed.replace("Apresentamos este apartamento T2+1", "RESERVADO - Apartamento T2+1")
    job = await _run(db_session, changed.encode("utf-8"))

    assert job.status == "completed"
    statuses = await _statuses(db_session)
    assert statuses["101"] == "removed" and statuses["107"] == "removed"
    assert [s for k, s in statuses.items() if k not in ("101", "107")] == ["active"] * 4

    p = job.progress
    assert p["new_listings"] == 0 and p["unchanged_listings"] == 4
    assert p["removed_listings"] == 2
    assert p["skipped_sold"] == 2, "106 was already reserved in the sample, 107 is now too"
    assert p["deleted_listings"] == 1, "only 101 is left for the final step: 107 was retired on the spot"

    # the history says why each one went
    reasons = {}
    for change in (await db_session.execute(select(ListingChange).where(ListingChange.change_type == "removed"))).scalars():
        listing = await db_session.get(Listing, change.listing_id)
        reasons[listing.source_url.rsplit("=", 1)[-1]] = (change.changes or {}).get("reason")
    assert reasons == {"101": "missing", "107": "sold"}


async def test_an_empty_or_broken_feed_fails_the_job_and_keeps_the_stored_listings(db_session):
    await _run(db_session, SAMPLE)
    before = await _statuses(db_session)

    for content in (None, b"<html>maintenance</html>", b"<root><kyero/></root>"):
        job = await _run(db_session, content)
        assert job.status == "failed"
        assert await _statuses(db_session) == before


# ── configuration ────────────────────────────────────────────────────────────────────────────────────

def test_the_d31_site_config_is_valid():
    data = json.loads((ROOT / "docs" / "site-configs" / "d31.json").read_text(encoding="utf-8"))
    config = SiteConfigCreate(**data)
    assert config.pagination_type == "feed"
    assert config.selectors["feed_district_codes"] == ["31", "32"]
    assert config.ami_licence == "23602"
