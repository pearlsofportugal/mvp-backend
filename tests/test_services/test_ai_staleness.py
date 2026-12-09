"""Stale-copy detection, legacy adoption, failure backoff and the worker flow built on them."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app import enrich_worker
from app.adapters import gemini_adapter as adapter_module
from app.adapters.gemini_adapter import GeminiAdapter
from app.config import settings
from app.core.exceptions import EnrichmentError
from app.core.lifecycle import STATUS_REMOVED
from app.models.listing_model import Listing
from app.schemas.ai_enrichment_schema import ListingTranslationRequest, LocaleEnrichmentOutput
from app.services import ai_staleness_service as staleness
from app.services.ai_enrichment_service import _build_multilang_prompt, enrich_listing_translations
from app.utils.ai_input_hash import AI_INPUT_FIELDS, compute_ai_input_hash

COPY = {"pt": {"title": "t", "description": "d", "meta_description": "m"}}
OLD = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _listing(**kw) -> Listing:
    base = dict(
        source_partner="a", source_url=f"https://a/{uuid4()}", title="Apartamento T2", property_type="Apartamento",
        typology="T2", bedrooms=2, bathrooms=1, area_useful_m2=80.0, district="Porto", county="Gaia", parish="Canidelo",
        energy_certificate="B", has_garage=True, has_pool=False, has_elevator=True, has_balcony=False,
        description_clean="Luminoso e perto da praia.", price_amount=Decimal("250000"), price_currency="EUR",
    )
    base.update(kw)
    return Listing(**base)


async def _add(db, **kw) -> Listing:
    listing = _listing(**kw)
    db.add(listing)
    await db.commit()
    return listing


def _enriched(**kw) -> Listing:
    """An enriched listing whose stored hash is current."""
    listing = _listing(enriched_translations=COPY, **kw)
    listing.ai_input_hash = compute_ai_input_hash(listing)
    return listing


class TestInputHash:
    def test_each_prompt_input_moves_the_hash(self):
        base = compute_ai_input_hash(_listing())
        changes = {
            "title": "Outro", "property_type": "Moradia", "typology": "T3", "bedrooms": 3, "bathrooms": 2,
            "area_useful_m2": 90.0, "district": "Lisboa", "county": "Sintra", "parish": "Colares",
            "energy_certificate": "A", "has_garage": False, "has_pool": True, "has_elevator": False, "has_balcony": True,
        }
        assert set(changes) == set(AI_INPUT_FIELDS)  # a new prompt input must be added to this test too
        for field, value in changes.items():
            assert compute_ai_input_hash(_listing(**{field: value})) != base, field
        assert compute_ai_input_hash(_listing(description_clean="Texto diferente.")) != base

    def test_what_the_prompt_does_not_see_leaves_it_alone(self):
        base = compute_ai_input_hash(_listing())
        assert compute_ai_input_hash(_listing(price_amount=Decimal("199000"))) == base  # a price change costs no AI call
        assert compute_ai_input_hash(_listing(price_currency="USD", contacts={"phone": "1"}, full_address="Rua X")) == base
        assert compute_ai_input_hash(_listing(title="  Apartamento   T2 ")) == base  # whitespace only

    def test_description_follows_the_prompts_precedence(self):
        a = compute_ai_input_hash(_listing(description_clean=None, description="D", raw_description="R"))
        assert a == compute_ai_input_hash(_listing(description_clean="D", description=None, raw_description=None))
        assert a != compute_ai_input_hash(_listing(description_clean=None, description=None, raw_description="R"))

    def test_the_prompt_no_longer_contains_the_price(self):
        prompt = _build_multilang_prompt(_listing(price_amount=Decimal("123456")), ["kw"], ["pt"])
        assert "123456" not in prompt and "Price:" not in prompt
        assert "Typology: T2" in prompt and "Luminoso e perto da praia." in prompt


class TestAdoption:
    async def test_legacy_enriched_listings_are_stamped_without_touching_updated_at(self, db_session):
        legacy = await _add(db_session, enriched_translations=COPY, updated_at=OLD)
        fresh = await _add(db_session)  # no copy yet: nothing to adopt
        gone = await _add(db_session, enriched_translations=COPY, status=STATUS_REMOVED)

        assert await staleness.adopt_legacy_hashes(db_session, []) == 1
        for row in (legacy, fresh, gone):
            await db_session.refresh(row)
        assert legacy.ai_input_hash == compute_ai_input_hash(legacy)
        assert legacy.updated_at.replace(tzinfo=timezone.utc) == OLD  # the WordPress sync must not see a change
        assert fresh.ai_input_hash is None and gone.ai_input_hash is None
        assert await staleness.adopt_legacy_hashes(db_session, []) == 0  # idempotent

    async def test_adoption_respects_the_partner_filter(self, db_session):
        a = await _add(db_session, source_partner="a", enriched_translations=COPY)
        b = await _add(db_session, source_partner="b", enriched_translations=COPY)
        assert await staleness.adopt_legacy_hashes(db_session, ["a"]) == 1
        await db_session.refresh(a)
        await db_session.refresh(b)
        assert a.ai_input_hash and b.ai_input_hash is None


class TestStaleIds:
    async def test_only_listings_whose_inputs_changed_are_stale(self, db_session):
        up_to_date = _enriched()
        changed = _enriched()
        price_only = _enriched()
        db_session.add_all([up_to_date, changed, price_only])
        await db_session.commit()
        changed.description_clean = "Nova descrição, renovado em 2026."
        price_only.price_amount = Decimal("1")
        await db_session.commit()

        assert await staleness.stale_ids(db_session, [], set()) == [changed.id]

    async def test_scope_skip_and_limit(self, db_session):
        rows = [_enriched(source_partner="a"), _enriched(source_partner="a"), _enriched(source_partner="b")]
        removed = _enriched(status=STATUS_REMOVED)
        db_session.add_all(rows + [removed])
        await db_session.commit()
        for row in rows + [removed]:
            row.title = "Mudou"
        await db_session.commit()

        everything = await staleness.stale_ids(db_session, [], set())
        assert set(everything) == {r.id for r in rows}  # removed listings are never refreshed
        assert set(await staleness.stale_ids(db_session, ["b"], set())) == {rows[2].id}
        assert rows[0].id not in await staleness.stale_ids(db_session, [], {rows[0].id})
        assert len(await staleness.stale_ids(db_session, [], set(), limit=1)) == 1

    async def test_a_listing_with_no_hash_yet_is_not_stale_just_unknown(self, db_session):
        await _add(db_session, enriched_translations=COPY)
        assert await staleness.stale_ids(db_session, [], set()) == []


class TestBackoff:
    def test_delays_double_from_twelve_hours(self):
        assert [staleness.backoff_delay(n) for n in (1, 2, 3, 4)] == [timedelta(hours=h) for h in (12, 24, 48, 96)]

    async def test_a_failed_listing_waits_then_comes_back_then_is_given_up_on(self, db_session):
        now = datetime.now(timezone.utc)
        healthy = await _add(db_session)
        waiting = await _add(db_session, ai_failed_attempts=1, ai_last_failed_at=now - timedelta(hours=2))
        due = await _add(db_session, ai_failed_attempts=1, ai_last_failed_at=now - timedelta(hours=13))
        longer = await _add(db_session, ai_failed_attempts=3, ai_last_failed_at=now - timedelta(hours=30))
        gave_up = await _add(db_session, ai_failed_attempts=staleness.MAX_FAILED_ATTEMPTS, ai_last_failed_at=OLD)

        picked = set(await enrich_worker.pending_ids(db_session, [], False, set(), 50))
        assert picked == {healthy.id, due.id}  # 'longer' needs 48h, 'waiting' 12h, 'gave_up' is out
        assert longer.id not in picked and waiting.id not in picked and gave_up.id not in picked

        forced = set(await enrich_worker.pending_ids(db_session, [], True, set(), 50))
        assert gave_up.id in forced  # --force is the way back in

    async def test_record_failure_counts_and_keeps_updated_at(self, db_session):
        listing = await _add(db_session, updated_at=OLD)
        factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
        with patch("app.database.async_session_factory", factory):
            await staleness.record_failure(listing.id, "x" * 900)
            await staleness.record_failure(listing.id, "boom")
        await db_session.refresh(listing)
        assert listing.ai_failed_attempts == 2 and listing.ai_last_error == "boom"
        assert listing.ai_last_failed_at is not None
        assert listing.updated_at.replace(tzinfo=timezone.utc) == OLD

    async def test_record_failure_never_raises(self):
        with patch("app.database.async_session_factory", side_effect=RuntimeError("db down")):
            await staleness.record_failure(uuid4(), "boom")


class TestApplyStampsTheCopy:
    async def test_persisting_copy_records_its_hash_and_clears_failures(self, db_session):
        listing = await _add(db_session, ai_failed_attempts=3, ai_last_failed_at=OLD, ai_last_error="old")
        request = ListingTranslationRequest(
            listing_id=listing.id, locales=["pt"], apply=True,
            translation_values={"pt": LocaleEnrichmentOutput(title="t", description="d", meta_description="m")},
        )
        await enrich_listing_translations(listing, request)
        await db_session.commit()
        await db_session.refresh(listing)
        assert listing.ai_input_hash == compute_ai_input_hash(listing)
        assert listing.ai_enriched_at is not None
        assert (listing.ai_failed_attempts, listing.ai_last_failed_at, listing.ai_last_error) == (0, None, None)
        assert await staleness.stale_ids(db_session, [], set()) == []  # freshly written copy is not stale


class _Session:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *a):
        return False


class TestWorkerFlow:
    def _patches(self, *, pending, stale, calls):
        queue = list(pending)

        async def fake_pending(db, partners, force, skip, limit):
            return [i for i in queue if i not in skip][:limit]

        async def fake_enrich(lid, locales, force):
            calls.append((lid, force))
            return "enriched"

        adopt = AsyncMock(return_value=7)
        stale_fn = AsyncMock(return_value=list(stale))
        return [
            patch("app.database.async_session_factory", lambda: _Session()),
            patch.object(enrich_worker, "pending_ids", fake_pending),
            patch.object(enrich_worker, "enrich_one", fake_enrich),
            patch.object(enrich_worker, "adopt_legacy_hashes", adopt),
            patch.object(enrich_worker, "stale_ids", stale_fn),
        ], adopt, stale_fn

    async def _run(self, patches, **kw):
        for p in patches:
            p.start()
        try:
            return await enrich_worker.run([], ["pt"], kw.pop("force", False), concurrency=1, limit=kw.pop("limit", 0), **kw)
        finally:
            for p in patches:
                p.stop()

    async def test_stale_listings_are_refreshed_with_force_after_the_new_ones(self, capsys):
        calls = []
        patches, adopt, stale_fn = self._patches(pending=["n1", "n2"], stale=["s1", "s2"], calls=calls)
        counts = await self._run(patches, include_stale=True)

        assert calls == [("n1", False), ("n2", False), ("s1", True), ("s2", True)]
        assert counts["enriched"] == 4
        adopt.assert_awaited_once()
        assert "adopted=7 stale=2" in capsys.readouterr().out

    async def test_stale_pass_is_off_by_default_and_with_skip_stale(self):
        calls = []
        patches, adopt, stale_fn = self._patches(pending=["n1"], stale=["s1"], calls=calls)
        await self._run(patches)  # include_stale defaults to False
        assert calls == [("n1", False)]
        adopt.assert_not_awaited()
        stale_fn.assert_not_awaited()

    async def test_force_does_not_run_a_second_stale_pass(self):
        calls = []
        patches, adopt, stale_fn = self._patches(pending=["n1"], stale=["s1"], calls=calls)
        await self._run(patches, force=True, include_stale=True)
        assert calls == [("n1", True)]
        stale_fn.assert_not_awaited()

    async def test_limit_covers_new_and_stale_together(self):
        calls = []
        patches, _, stale_fn = self._patches(pending=["n1"], stale=["s1", "s2", "s3"], calls=calls)
        await self._run(patches, include_stale=True, limit=3)
        assert [c[0] for c in calls] == ["n1", "s1", "s2"]
        assert stale_fn.await_args.args[3] == 2  # asked for what is left of the limit


class TestFailureRecording:
    async def _enrich_one(self, exc):
        record = AsyncMock()

        class _DB(_Session):
            async def __aenter__(self):
                return SimpleNamespace(commit=AsyncMock())

        async def boom(listing, payload):
            raise exc

        async def fake_get(db, lid):
            return object()

        async def no_sleep(_):
            return None

        with patch("app.database.async_session_factory", lambda: _DB()), \
                patch("app.repositories.listings_repository.ListingRepository.get_listing_by_id", fake_get), \
                patch.object(enrich_worker, "enrich_listing_translations", boom), \
                patch.object(enrich_worker, "record_failure", record), \
                patch.object(enrich_worker.asyncio, "sleep", no_sleep):
            outcome = await enrich_worker.enrich_one(uuid4(), ["pt"], False)
        return outcome, record

    async def test_a_model_failure_counts_against_the_listing(self):
        outcome, record = await self._enrich_one(EnrichmentError("Failed to generate AI output"))
        assert outcome == "failed"
        record.assert_awaited_once()

    async def test_an_unexpected_error_counts_too(self):
        outcome, record = await self._enrich_one(ValueError("bad json"))
        assert outcome == "failed"
        assert "ValueError: bad json" in record.await_args.args[1]

    async def test_our_own_rate_limiter_does_not(self):
        outcome, record = await self._enrich_one(EnrichmentError("AI rate limit exceeded: max 20 requests per 60 seconds."))
        assert outcome == "failed"  # retries exhausted
        record.assert_not_awaited()


class TestThinkingLevel:
    def _config(self, monkeypatch, level):
        monkeypatch.setattr(settings, "google_genai_thinking_level", level)
        monkeypatch.setattr(adapter_module.ai_usage_service, "check_budget", lambda: None)
        monkeypatch.setattr(adapter_module.ai_usage_service, "record_call", lambda **kw: None)
        client = MagicMock()
        response = MagicMock()
        response.text = '{"pt": {}}'
        client.models.generate_content.return_value = response
        monkeypatch.setattr(adapter_module, "_get_client", lambda: client)
        GeminiAdapter().generate(system_instruction="s", prompt="p")
        return client.models.generate_content.call_args.kwargs["config"]

    def test_unset_keeps_the_models_default(self, monkeypatch):
        assert "thinking_config" not in self._config(monkeypatch, "")

    def test_a_level_is_passed_and_accepted_by_the_sdk(self, monkeypatch):
        from google.genai import types

        config = self._config(monkeypatch, "low")
        assert config["thinking_config"] == {"thinking_level": "LOW"}
        parsed = types.GenerateContentConfig(**config)  # what the real SDK validates at call time
        assert parsed.thinking_config.thinking_level == types.ThinkingLevel.LOW


async def test_enrichment_stats_still_work_with_the_new_columns(db_session):
    await _add(db_session)
    rows = (await db_session.execute(select(Listing.ai_failed_attempts))).scalars().all()
    assert rows == [0]  # ORM default and server default agree
