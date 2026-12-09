"""Hash of everything the SEO prompt reads from a listing.

The AI copy only needs regenerating when one of the facts it was written from changed. Storing this
hash next to the generated text lets the enrich worker tell "up to date" from "stale" without calling
the model. It deliberately leaves out what the prompt does not see — above all the price (a price
change must not cost a Gemini call to rewrite a text that never mentioned it), images, contacts and
crawl bookkeeping.

``AI_INPUT_FIELDS`` has to stay in step with ``_build_multilang_prompt``; a test pins that a change to
each field moves the hash and a change to the price does not.
"""
import hashlib
import json
from typing import Any

from app.utils.content_hash import _norm

AI_INPUT_FIELDS: tuple[str, ...] = (
    "title", "property_type", "typology", "bedrooms", "bathrooms", "area_useful_m2",
    "district", "county", "parish", "energy_certificate",
    "has_garage", "has_pool", "has_elevator", "has_balcony",
)


def prompt_description(listing: Any) -> str:
    """The description text the prompt is written from (same precedence as the prompt builder)."""
    return getattr(listing, "description_clean", None) or getattr(listing, "description", None) \
        or getattr(listing, "raw_description", None) or ""


def compute_ai_input_hash(listing: Any) -> str:
    """SHA-256 over the normalised prompt inputs of ``listing`` (an ORM row or any attribute holder)."""
    payload = {field: _norm(getattr(listing, field, None)) for field in AI_INPUT_FIELDS}
    payload["description"] = _norm(prompt_description(listing))
    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
