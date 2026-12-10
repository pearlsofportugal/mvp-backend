"""Which parts of a listing a re-scrape changed.

Compares the same fields, normalised the same way, as ``content_hash`` — so a listing counts as
"changed" exactly when this returns something.
"""
from collections.abc import Mapping, Sequence
from typing import Any

from app.utils.content_hash import CONTENT_FIELDS, _norm

# Long text: recording that it changed is enough; storing both versions every time is not worth it.
_NO_VALUES = frozenset({"raw_description", "description", "description_clean", "meta_description", "contacts"})
_DESCRIPTIONS = ("raw_description", "description", "description_clean")
_PRICE_PER_M2_SOURCES = ("price_amount", "area_useful_m2", "area_gross_m2", "area_land_m2")


def diff_content(
    old: Mapping[str, Any],
    new: Mapping[str, Any],
    old_media: Sequence[str] = (),
    new_media: Sequence[str] = (),
) -> dict[str, dict[str, Any]]:
    """``{field: {"old": x, "new": y}}``; long text maps to ``{}``; photos to counts added/removed."""
    changes: dict[str, dict[str, Any]] = {}
    for field in CONTENT_FIELDS:
        before, after = _norm(old.get(field)), _norm(new.get(field))
        if before != after:
            changes[field] = {} if field in _NO_VALUES else {"old": before, "new": after}

    # Values derived from other fields only add noise next to the field that caused them.
    if any(f in changes for f in _PRICE_PER_M2_SOURCES):
        changes.pop("price_per_m2", None)
    if any(f in changes for f in _DESCRIPTIONS):
        changes.pop("description_quality_score", None)

    before_media, after_media = [str(u) for u in old_media], [str(u) for u in new_media]
    if before_media != after_media:
        # 0 added and 0 removed means the same photos in another order
        changes["media"] = {
            "added": len(set(after_media) - set(before_media)),
            "removed": len(set(before_media) - set(after_media)),
        }
    return changes
