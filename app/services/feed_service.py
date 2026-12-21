"""Partner XML feeds (Kyero v3) turned into the raw dicts the mapper already normalises.

A feed partner publishes every listing in one XML file, so there is nothing to crawl: the file
is downloaded once and each ``<property>`` becomes a dict shaped like the HTML parser's output
(``title``, ``price``, ``raw_description``, ``images``, ...). From there the normal path applies
(``normalize_partner_payload`` -> upsert -> soft-delete what disappeared from the feed).

Kyero fields that never carry a usable value for us are handled here rather than in the mapper:
there is no title (built from the description's first line, or synthesised), a ``0`` price means
"on request", ``0`` rooms/baths mean "not applicable", and ``surface_area/plot`` is only a land
area for plots, villas and buildings (apartments repeat their built area in it).
"""
import re
from collections.abc import Iterable
from html import escape
from typing import Any

import defusedxml.ElementTree as ElementTree

from app.core.logging import get_logger
from app.core.vocabularies import normalize_property_type
from app.services.geo_normalizer import normalize_geo
from app.utils.coordinates import extract_coordinates

logger = get_logger(__name__)

FEED_MAX_BYTES = 25 * 1024 * 1024

# Kyero types whose ``plot`` surface really is land.
_LAND_TYPES = frozenset({"plot", "villa", "building"})
# Types that have a typology (T2, T3...); for the others a bedroom count means nothing.
_TYPOLOGY_TYPES = frozenset({"apartment", "villa", "building"})

_TITLE_MAX_CHARS = 90
_HEADLINE_NOUN = re.compile(
    r"^(?:apartamento|moradia|vivenda|terreno|pr[ée]dio|loja|armaz[ée]m|garagem|escrit[óo]rio|espa[çc]o|quinta|lote|edif[ií]cio)\b",
    re.IGNORECASE,
)
_URL_IN_TEXT = re.compile(r"""https?://[^\s<>"']+""")
_TYPOLOGY_IN_TEXT = re.compile(r"(?<![A-Za-z0-9])T\s?(\d{1,2})(?:\s?\+\s?(\d))?(?![A-Za-z0-9])")
_ENERGY_IN_TEXT = re.compile(
    r"certificado\s+energ[ée]tico\s*:\s*(isento|[A-G]\+{0,3})\b", re.IGNORECASE,
)
_PARISH_IN_TEXT = re.compile(
    r"freguesia\s+d[aeo]s?\s+([A-ZÀ-Ý][\w'’\- ]{2,40}?)(?=\s*[,.;:\n(]|\s+(?:no|na|em|do|da)\s|$)",
)
# "Reservado - Apartamento T2", "[VENDIDO] Moradia", "(Reservada)". Only the headline counts:
# descriptions legitimately say "vendido mobilado" or "vendido arrendado" further down.
_RESERVED_START = re.compile(
    r"^\W*(?:reservad[oa]|vendid[oa](?!\s+(?:arrendad|mobilad|com\b))|arrendad[oa]|sob\s+proposta|proposta\s+aceite)\b",
    re.IGNORECASE,
)
_RESERVED_TAG = re.compile(r"[\[(]\s*(?:reservad[oa]|vendid[oa]|arrendad[oa])\s*[\])]", re.IGNORECASE)


class FeedError(Exception):
    """The feed could not be downloaded or is not a feed we understand."""


def _text(el: Any, path: str) -> str:
    return (el.findtext(path) or "").strip()


def _positive(value: str) -> float | None:
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number > 0 else None


def _number(value: float) -> str:
    """Plain decimal text (``:g`` would turn 1500000 into '1.5e+06')."""
    return format(value, "f").rstrip("0").rstrip(".")


def _area(value: float | None) -> str | None:
    return None if value is None else f"{_number(value)} m²"


def is_reserved_headline(first_line: str) -> bool:
    """True when the listing's headline announces it as reserved / sold / let."""
    return bool(_RESERVED_START.search(first_line) or _RESERVED_TAG.search(first_line))


def _first_line(description: str) -> str:
    for line in description.splitlines():
        line = " ".join(line.split())
        if line:
            return line
    return ""


def _typology(kyero_type: str, beds: float | None, headline: str) -> str | None:
    if kyero_type not in _TYPOLOGY_TYPES:
        return None  # a plot "with a T1 ruin" is still a plot
    match = _TYPOLOGY_IN_TEXT.search(headline)
    if match:
        return f"T{match.group(1)}" + (f"+{match.group(2)}" if match.group(2) else "")
    return f"T{int(beds)}" if beds else None


def _headline_title(headline: str) -> str | None:
    """The first line when it reads like a headline; else its first clause if that starts with a property noun."""
    if not headline:
        return None
    if len(headline) <= _TITLE_MAX_CHARS and not headline.endswith((".", ":", ";")):
        return headline
    clause = re.split(r"[,;:–—]|\s-\s", headline, maxsplit=1)[0].strip()
    if 15 <= len(clause) <= _TITLE_MAX_CHARS and _HEADLINE_NOUN.match(clause):
        return clause
    return None


def _coordinates_from_text(description: str) -> tuple[str | None, str | None]:
    """Coordinates carried by Google Maps links in the description (the feed has no location block).

    Reuses the page extractor, which skips ambiguous results (several different points).
    """
    links = _URL_IN_TEXT.findall(description)
    found = extract_coordinates("".join(f'<a href="{escape(u, quote=True)}"></a>' for u in links)) if links else None
    return (str(found.latitude), str(found.longitude)) if found else (None, None)


def _title(headline: str, label: str, typology: str | None, town: str, land: float | None, rent: bool) -> str:
    """A headline-like first line, else "<Tipo> <Tn> em <concelho>"."""
    if title := _headline_title(headline):
        return title
    parts = [label]
    if typology:
        parts.append(typology)
    if rent:
        parts.append("para arrendar")
    if land and label == "Terreno":
        parts.append(f"com {int(land):,} m²".replace(",", " "))
    if town:
        parts.append(f"em {town}")
    return " ".join(parts)


def _parish(description: str, district: str, county: str) -> str | None:
    """A parish named in the text, kept only when it exists in that county (else it would be noise)."""
    match = _PARISH_IN_TEXT.search(description)
    if not match:
        return None
    candidate = match.group(1).strip()
    return candidate if normalize_geo(district, county, candidate).parish_code else None


def kyero_property_to_raw(prop: Any) -> dict[str, Any]:
    """One Kyero ``<property>`` -> the raw dict ``normalize_partner_payload`` expects."""
    kyero_type = _text(prop, "type").lower()
    label = normalize_property_type(kyero_type) or "Outro"
    district, county = _text(prop, "province"), _text(prop, "town")
    rent = _text(prop, "price_freq").lower() not in ("", "sale")
    description = (prop.findtext("desc/pt") or "").replace("\r", "").strip()
    headline = _first_line(description)

    beds, baths = _positive(_text(prop, "beds")), _positive(_text(prop, "baths"))
    built, plot = _positive(_text(prop, "surface_area/built")), _positive(_text(prop, "surface_area/plot"))
    land = plot if kyero_type in _LAND_TYPES else None
    typology = _typology(kyero_type, beds, headline)

    price = _positive(_text(prop, "price"))
    energy = _text(prop, "energy_rating/consumption").upper()
    if energy not in {"A", "A+", "B", "B-", "C", "D", "E", "F", "G"}:
        in_text = _ENERGY_IN_TEXT.search(description)
        energy = in_text.group(1).upper() if in_text else ""

    images = list(dict.fromkeys(u for u in (_text(i, "url") for i in prop.findall("images/image")) if u))
    url_el = prop.find("url")
    url = _text(prop, "url/pt") or next(
        (child.text.strip() for child in (url_el if url_el is not None else []) if child.text), ""
    )

    latitude, longitude = _text(prop, "location/latitude") or None, _text(prop, "location/longitude") or None
    if not (latitude and longitude):
        latitude, longitude = _coordinates_from_text(description)

    raw: dict[str, Any] = {
        "url": url,
        "property_id": _text(prop, "ref") or _text(prop, "id"),
        "title": _title(headline, label, typology, county, land, rent),
        "headline": headline,
        "business_type": "Arrendamento" if rent else "Venda",
        "property_type": label,
        "typology": typology,
        "bedrooms": int(beds) if beds else None,
        "bathrooms": int(baths) if baths else None,
        "price": f"{_number(price)} €" if price else "Preço sob consulta",
        "gross_area": _area(built),
        "land_area": _area(land),
        "energy_certificate": energy or None,
        "district": district,
        "county": county,
        "parish": _parish(description, district, county),
        "location": ", ".join(part for part in (county, district) if part),
        "raw_description": description,
        "images": images,
        "alt_texts": [""] * len(images),
        "image_sizes": {},
        "video_url": _text(prop, "video_url") or None,
        "latitude": latitude,
        "longitude": longitude,
        "is_sold": is_reserved_headline(headline),
    }
    if _text(prop, "pool") == "1":
        raw["swimming_pool"] = "Yes"  # 0 only means "not flagged": the description may still say otherwise
    return raw


def parse_kyero_feed(content: bytes) -> list[dict[str, Any]]:
    """Every ``<property>`` of a Kyero feed as a raw dict. Raises FeedError on anything unusable."""
    if len(content) > FEED_MAX_BYTES:
        raise FeedError(f"feed is larger than {FEED_MAX_BYTES // (1024 * 1024)} MB")
    try:
        root = ElementTree.fromstring(content)
    except (ElementTree.ParseError, ValueError) as exc:  # defusedxml also raises on entity tricks
        raise FeedError(f"feed is not valid XML: {exc}") from exc
    if root.find("kyero") is None and root.findall("property") == []:
        raise FeedError("feed has no <kyero> header and no <property> elements")
    entries: list[dict[str, Any]] = []
    for prop in root.findall("property"):
        try:
            entries.append(kyero_property_to_raw(prop))
        except Exception as exc:  # one bad entry must not lose the whole feed
            logger.warning("Skipping unreadable feed entry %s: %s", _text(prop, "ref") or _text(prop, "id"), exc)
    return entries


def select_districts(entries: Iterable[dict[str, Any]], district_codes: Iterable[str]) -> tuple[list[dict[str, Any]], int]:
    """Keep the entries whose district resolves to one of ``district_codes`` ("31" Madeira, "32" Porto Santo).

    Returns (kept, number dropped). With no codes configured nothing is filtered.
    """
    wanted = {str(code) for code in district_codes}
    entries = list(entries)
    if not wanted:
        return entries, 0
    kept = [e for e in entries if normalize_geo(e.get("district"), e.get("county"), None).district_code in wanted]
    return kept, len(entries) - len(kept)
