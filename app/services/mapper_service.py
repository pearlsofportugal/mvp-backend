"""Mapper service — normalizes raw parsed data into the canonical schema and DB models.

Handles:
- Price parsing: "250 000 €" → (250000.0, "EUR")
- Area parsing: "120 m²" → 120.0
- Boolean mapping: "Yes"/None → True/False
- Typology → bedrooms extraction: "T3" → 3
- Date parsing: various formats → datetime
- Image list → MediaAsset records
- Price-per-m2 calculation: price / gross_area

CONFIGURATION:
  - Currency symbol mappings loaded from 'character_mappings' table (category='currency')
  - Configurations are cached with TTL for performance

Expandable per partner — dispatcher pattern.
"""
import asyncio
from itertools import zip_longest
import re
from collections.abc import Callable
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.core.normalizer import normalize_energy_certificate
from app.core.logging import get_logger
from app.database import async_session_factory
from app.services.geo_normalizer import normalize_geo
from app.services.attribute_extractor import extract_attributes
from app.services.description_cleaner import clean_description, score_description
from app.core.vocabularies import PROPERTY_TYPE_OTHER, normalize_property_type, normalize_typology
from app.utils.coordinates import is_plausible_portugal
from app.utils.images import dimensions_from_url, ximo_original_url
from app.schemas.property_schema import (
    Address,
    ListingFlags,
    MediaAsset,
    Money,
    PropertySchema,
)

logger = get_logger(__name__)


# ═══════════════════════════════════════════════════════════
# Configuration Cache
# ═══════════════════════════════════════════════════════════
_TYPOLOGY_PATTERN = re.compile(r"\b[TtVv](\d+)\b")
_EGO_REF_PATTERN = re.compile(r"^Ref\.\s*")
_CLEAN_DESC_PREFIX_PATTERN = re.compile(r"^(descriç[aã]o|description)\s*[:\-]?\s*", re.IGNORECASE)
_CLEAN_DESC_PUNCT_SPACES = re.compile(r"\s+([,.;:!?])")
_CLEAN_DESC_MISSING_SPACES = re.compile(r"([.!?;:])(\S)")
_MULTIPLE_SPACES_PATTERN = re.compile(r"\s+")
_URL_LOCATION_PATTERN = re.compile(r"/Imovel/[^/]+/[^/]+/([^/?#]+)/([^/?#]+)/([^/?#]+)/\d+")


_CURRENCY_MAP_CACHE: dict[str, str] = {}
_CACHE_TIMESTAMP: datetime | None = None
_CACHE_TTL_SECONDS = 300  # 5 minutes
_CACHE_LOCK = asyncio.Lock()

# Default fallback currency mappings
_DEFAULT_CURRENCY_MAP = {
    "€": "EUR",
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
    "$": "USD",
    "usd": "USD",
    "£": "GBP",
    "gbp": "GBP",
    "R$": "BRL",
    "brl": "BRL",
    "¥": "JPY",
    "jpy": "JPY",
}

CRITICAL_SCHEMA_FIELDS = ("title", "price", "property_type", "district")


def missing_critical_schema_fields(schema: PropertySchema) -> list[str]:
    """Return which of the critical listing fields are absent from the
    normalized schema — checked here (not on the raw parser dict) because
    some partners derive these fields purely in the mapper (URL parsing,
    fixed constants) rather than from an HTML selector, e.g. bpaproperty's
    property_type (from the URL slug) and district (hardcoded "Faro"), or
    realkey's URL-derived district. A price-on-request listing is not
    "missing" a price — it genuinely has none.
    """
    missing = []
    if not schema.title or not schema.title.strip():
        missing.append("title")
    if schema.price.amount is None and not schema.price_on_request:
        missing.append("price")
    if not schema.property_type or not schema.property_type.strip():
        missing.append("property_type")
    if not schema.address.region or not schema.address.region.strip():
        missing.append("district")
    return missing


_NUMERIC_TITLE_RE = re.compile(r"^\s*\d{1,5}\s*$")


def parse_coordinates(lat: Any, lng: Any) -> tuple[float | None, float | None]:
    """Coerce raw lat/lng to floats; (None, None) unless the pair is plausibly in Portugal."""
    try:
        la, lo = float(lat), float(lng)
    except (TypeError, ValueError):
        return None, None
    return (la, lo) if is_plausible_portugal(la, lo) else (None, None)


def _first_known(*values: bool | None) -> bool | None:
    """First value that is not None (False counts: an explicit "no" beats a guess)."""
    return next((v for v in values if v is not None), None)


def _canonical_property_type(raw: str | None, source_partner: str) -> str | None:
    canonical = normalize_property_type(raw)
    if canonical == PROPERTY_TYPE_OTHER:
        # Surfaces vocabulary gaps instead of silently burying them in "Outro".
        logger.info("Unrecognised property_type %r from %s → %s", raw, source_partner, PROPERTY_TYPE_OTHER)
    return canonical


def is_junk_listing(schema: PropertySchema) -> bool:
    """True for pages that parsed into a shell rather than a property.

    A rendered error page (``<h1>410</h1>``) normalises to a numeric title with
    no property type and no price. A real listing missing one of those is merely
    incomplete (see ``missing_critical_schema_fields``); missing all three is not
    a listing at all and must never be stored or overwrite a good record.
    """
    title = (schema.title or "").strip()
    title_is_junk = not title or bool(_NUMERIC_TITLE_RE.match(title))
    no_type = not (schema.property_type or "").strip()
    no_price = schema.price.amount is None and not schema.price_on_request
    return title_is_junk and no_type and no_price


_LISTING_STRING_LIMITS = {
    "partner_id": 255,
    "source_partner": 50,
    "source_url": 2048,
    "title": 500,
    "business_type": 20,
    "property_type": 50,
    "condition": 50,
    "typology": 10,
    "floor": 20,
    "price_currency": 3,
    "district": 100,
    "county": 100,
    "parish": 100,
    "full_address": 500,
    "energy_certificate": 20,
    "advertiser": 255,
    "contacts": 500,
    "page_title": 500,
}

# ───────── Price Parsing ─────────

PRICE_ON_REQUEST = Decimal("-1")

_PRICE_PATTERN = re.compile(r"[\d][0-9\s.,]*[\d]|[\d]")

_PRICE_ON_REQUEST_PATTERN = re.compile(
    r"sob\s+consulta|on\s+request|price\s+on\s+request|a\s+definir|consultar|sob\s+pedido|"
    r"call\s+for\s+price|contact\s+(?:us\s+)?for\s+(?:the\s+)?price|upon\s+request|\bPOA\b|preço\s+a\s+combinar",
    re.IGNORECASE,
)
# ───────── Area Parsing ─────────

_AREA_PATTERN = re.compile(r"([\d\s.,]+)\s*m[²2]?", re.IGNORECASE)
# ───────── Date Parsing ─────────

_DATE_FORMATS = [
    "%Y-%m-%d",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y/%m/%d",
]
async def _load_currency_map() -> dict[str, str]:
    """Load currency symbol mappings from DB with caching."""
    global _CURRENCY_MAP_CACHE, _CACHE_TIMESTAMP

    now = datetime.now(timezone.utc)

    # Fast path — no lock needed for a read when cache is warm
    if (
        _CACHE_TIMESTAMP
        and _CURRENCY_MAP_CACHE
        and (now - _CACHE_TIMESTAMP).total_seconds() < _CACHE_TTL_SECONDS
    ):
        return _CURRENCY_MAP_CACHE

    async with _CACHE_LOCK:
        # Re-check after acquiring the lock — another coroutine may have
        # already populated the cache while we were waiting.
        now = datetime.now(timezone.utc)
        if (
            _CACHE_TIMESTAMP
            and _CURRENCY_MAP_CACHE
            and (now - _CACHE_TIMESTAMP).total_seconds() < _CACHE_TTL_SECONDS
        ):
            return _CURRENCY_MAP_CACHE

        try:
            from sqlalchemy import select
            from app.models.field_mapping_model import CharacterMapping

            async with async_session_factory() as db:
                result = await db.execute(
                    select(CharacterMapping).where(
                        CharacterMapping.category == "currency",
                        CharacterMapping.is_active.is_(True),
                    )
                )
                mappings = result.scalars().all()

                if mappings:
                    currency_map = {m.source_chars: m.target_chars for m in mappings}
                    # Add lowercase variants
                    extended_map = {}
                    for k, v in currency_map.items():
                        extended_map[k] = v
                        extended_map[k.lower()] = v

                    _CURRENCY_MAP_CACHE = extended_map
                    _CACHE_TIMESTAMP = now
                    logger.debug("Loaded %d currency mappings from DB", len(currency_map))
                    return _CURRENCY_MAP_CACHE

        except Exception as e:
            logger.warning("Could not load currency map from DB: %s. Using defaults.", str(e))

    return _DEFAULT_CURRENCY_MAP


def _get_currency_map() -> dict[str, str]:
    """Get cached currency map synchronously."""
    if _CURRENCY_MAP_CACHE:
        return _CURRENCY_MAP_CACHE
    return _DEFAULT_CURRENCY_MAP


def invalidate_mapper_cache():
    """Clear the mapper configuration cache (call after config updates)."""
    global _CURRENCY_MAP_CACHE, _CACHE_TIMESTAMP
    _CURRENCY_MAP_CACHE = {}
    _CACHE_TIMESTAMP = None
    logger.info("Mapper configuration cache invalidated")


async def init_mapper_cache() -> None:
    """Initialize the mapper cache by loading currency mappings from DB.
    
    Call this at application startup or before first scrape.
    """
    await _load_currency_map()




_MIN_PLAUSIBLE_PRICE = {
    "sale": Decimal("1000"),
    "rent": Decimal("50"),
}
_DEFAULT_MIN_PLAUSIBLE_PRICE = Decimal("50")

# Site chrome (header/footer logo, favicons, sprites) sits in `raw["images"]`
# right alongside real photos — often first, since it's near the top of the
# page in DOM order. Filtered out of the gallery (see _build_gallery); the cover
# is the first image that survives. Mirrors the "negative" keyword list
# selector_suggester.py already uses to de-score logo/icon/avatar candidates.
_JUNK_IMAGE_RE = re.compile(
    r"logo|favicon|sprite|placeholder|/icon[-_./]|/flags?/|[-_/]flag[-_.]|"
    # tracking pixels (facebook.com/tr?id=... on ville.pt)
    r"facebook\.com/tr|doubleclick|googletagmanager|analytics|pixel|"
    # language switchers (pinkrealestate.pt: mod_languages/images/en_gb.gif)
    r"mod_languages|/lang(?:uages?)?/|[-_/](?:en|pt|es|fr|de)[-_](?:gb|pt|us|es|fr|de)\.|"
    # agent/team portraits (algarve-property-agency.com: storage/team/employees/x.jpg)
    r"/team/|employee|/agents?/|avatar|/staff/|broker|consultor|"
    # static maps and unrendered template placeholders ({{Property.X}})
    r"listingsmaps|staticmap|[-_/.]maps?[-_/.]|\{\{|%7b%7b|"
    r"transp|spacer|blank\.|1x1|qr[-_]?code|"
    # trust/compliance badges & payment/social icons (livro_reclamacoes.png on casaecomigo)
    r"reclama|badge|/seals?/|selo[-_.]|paypal|mastercard|visa[-_.]|social[-_]",
    re.IGNORECASE,
)
# Flat graphics: logos, maps and badges are PNG/GIF; listing photos are
# essentially always JPEG/WebP. Used to *prefer* a photo, not to exclude PNGs
# outright (some sites do serve PNG photos).
_FLAT_GRAPHIC_EXT_RE = re.compile(r"\.(?:png|gif|bmp|ico)(?:\?|$)", re.IGNORECASE)
# `url.endswith(".svg")` misses "logo.svg?v=abc123" — a cache-busting query
# string is the common case, not the exception. Match the extension anywhere
# before a `?` or the end, not just at the very end of the raw string.
_SVG_EXTENSION_RE = re.compile(r"\.svg(?:\?|$)", re.IGNORECASE)


def _looks_like_junk_image(url: str) -> bool:
    if _SVG_EXTENSION_RE.search(url):
        return True
    return bool(_JUNK_IMAGE_RE.search(url))


def _build_gallery(
    images: list | None,
    alt_texts: list | None,
    sizes: dict[str, tuple[int | None, int | None]] | None = None,
) -> list[MediaAsset]:
    """Full gallery in page order, site chrome removed, cover first.

    Logos/icons often sit at ``images[0]`` (top of the DOM), so the cover is the
    first non-flat-graphic photo and is moved to position 0; the remaining photos
    keep their page order. If *everything* looks like junk (JS-rendered gallery
    where only the logo is in the static HTML) the gallery is empty — no cover is
    better than a wrong one. Duplicate URLs are dropped.
    """
    seen: set[str] = set()
    usable: list[tuple[str, str | None]] = []
    for url, alt in zip_longest(images or [], alt_texts or [], fillvalue=None):
        if not url or url in seen or _looks_like_junk_image(url):
            continue
        seen.add(url)
        usable.append((url, alt))
    cover_idx = next((i for i, (url, _) in enumerate(usable) if not _FLAT_GRAPHIC_EXT_RE.search(url)), 0)
    if usable and cover_idx:
        usable.insert(0, usable.pop(cover_idx))
    gallery = []
    for i, (url, alt) in enumerate(usable):
        width, height = (sizes or {}).get(url) or (None, None)
        if not (width and height) and (from_url := dimensions_from_url(url)):
            width, height = from_url
        gallery.append(MediaAsset(url=url, alt_text=alt, type="photo", position=i, width=width, height=height))
    return gallery


def parse_price(
    raw: str | None,
    business_type: str | None = None,
) -> tuple[Decimal | None, str | None]:
    """Parse a price string like '250 000 €' into (Decimal(250000), 'EUR').

    Returns (Decimal('-1'), None) for 'price on request' strings.
    Returns (None, None) for empty input or unparseable strings.

    `business_type` tunes the "suspiciously low" sanity floor — rent listings
    are routinely priced well under 1000 (e.g. a room at 350 EUR/month), so
    the sale-oriented floor must not reject them.
    """
    if not raw:
        return None, None

    # Preço sob consulta — sentinela -1
    if _PRICE_ON_REQUEST_PATTERN.search(raw):
        return PRICE_ON_REQUEST, None

    match = _PRICE_PATTERN.search(raw)
    if not match:
        logger.warning("No numeric pattern found in price string: '%s'", raw)
        return None, None

    num_str = re.sub(r"\s+", "", match.group())

    if "," in num_str and "." in num_str:
        num_str = num_str.replace(".", "").replace(",", ".")
    elif "," in num_str:
        parts = num_str.split(",")
        if len(parts[-1]) == 2:
            num_str = num_str.replace(",", ".")
        else:
            num_str = num_str.replace(",", "")
    elif "." in num_str:
        parts = num_str.split(".")
        if all(len(p) == 3 for p in parts[1:]):
            num_str = num_str.replace(".", "")

    try:
        amount = Decimal(num_str)
    except Exception:
        logger.warning("Failed to parse price amount from: '%s'", raw)
        return None, None

    min_plausible = _MIN_PLAUSIBLE_PRICE.get(business_type or "", _DEFAULT_MIN_PLAUSIBLE_PRICE)
    if amount < min_plausible:
        logger.warning("Suspiciously low price (%s) parsed from: '%s'", amount, raw)
        return None, None

    currency_map = _get_currency_map()
    currency = "EUR"
    raw_lower = raw.lower()
    for symbol, code in sorted(currency_map.items(), key=lambda x: -len(x[0])):
        if symbol in raw_lower or symbol in raw:
            currency = code
            break

    return amount, currency




def parse_area(raw: str | int | float | None) -> float | None:
    """Parse an area string like '120 m²' into 120.0.

    Also accepts a bare int/float, for the same reason as parse_int (LLM JSON
    fields can come back as numbers instead of strings).
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)

    match = _AREA_PATTERN.search(raw)
    if not match:
        # Try just extracting a number
        num_match = re.search(r"[\d.,]+", raw)
        if num_match:
            try:
                return float(num_match.group().replace(",", ".").replace(" ", ""))
            except ValueError:
                return None
        return None

    num_str = match.group(1).strip().replace(" ", "")
    num_str = _normalize_decimal_separators(num_str)
    try:
        return float(num_str)
    except ValueError:
        return None


def _normalize_decimal_separators(num_str: str) -> str:
    """Resolve mixed '.'/',' thousands vs. decimal separators into a plain float string.

    Handles European (1.500,50), American (1,234.56), and thousands-only
    (2.408 / 2,408) formats — same heuristic used by parse_price.
    """
    if "," in num_str and "." in num_str:
        if num_str.rfind(",") > num_str.rfind("."):
            # European: '.' is the thousands separator, ',' is decimal
            return num_str.replace(".", "").replace(",", ".")
        # American: ',' is the thousands separator, '.' is decimal
        return num_str.replace(",", "")

    if "," in num_str:
        # A lone comma is ambiguous between English thousands ("1,729" = 1729)
        # and European decimal ("120,5" = 120.5) notation — English-language
        # listing sites (portugalproperty.com, Savills, ...) use the former.
        # Same digit-grouping heuristic parse_price already uses: every group
        # after the first comma being exactly 3 digits means thousands, not a
        # decimal fraction (a sqm value is never written to 3 decimal places).
        parts = num_str.split(",")
        if len(parts) > 1 and len(parts[0]) <= 3 and all(len(p) == 3 for p in parts[1:]):
            return num_str.replace(",", "")
        return num_str.replace(",", ".")

    if "." in num_str:
        parts = num_str.split(".")
        if all(len(p) == 3 for p in parts[1:]):
            return num_str.replace(".", "")

    return num_str


# ───────── Integer Parsing ─────────

def parse_int(raw: str | int | float | None) -> int | None:
    """Parse integer from string, handling 'T3' → 3 for typology.

    Also accepts a bare int/float — the LLM fallback's JSON response returns
    numeric fields (bedrooms, bathrooms) as actual numbers, not strings, and
    this used to crash re.search() with TypeError.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    match = re.search(r"\d+", raw)
    if match:
        return int(match.group())
    return None


# ───────── Boolean Mapping ─────────

def parse_bool(raw: str | None) -> bool | None:
    """Map 'Yes'/truthy values to True, None/empty to None."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    raw_lower = raw.strip().lower()
    if raw_lower in ("yes", "sim", "true", "1", "✓", "✔"):
        return True
    if raw_lower in ("no", "não", "false", "0"):
        return False
    # Numeric string: positive number → True (e.g. garage count "3" → has_garage=True)
    try:
        return float(raw_lower) > 0
    except ValueError:
        pass
    return None




def parse_date(raw: str | None) -> datetime | None:
    """Parse a date string in various formats."""
    if not raw:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(raw.strip(), fmt)
        except ValueError:
            continue
    logger.warning("Failed to parse date: '%s'", raw)
    return None


# ───────── Typology → Bedrooms ─────────

def typology_to_bedrooms(typology: str | None) -> int | None:
    """Extract bedrooms from typology string.

    Handles:
    - T-series apartments: 'T3' → 3, 'T0' → 0
    - V-series villas (Portuguese moradias): 'V4' → 4, 'V3' → 3
    """
    if not typology:
        return None
    match = _TYPOLOGY_PATTERN.search(typology)
    if match:
        return int(match.group(1))
    return None


# ───────── Price per m² Calculation ─────────

def calculate_price_per_m2(
    price_amount: Decimal | None,
    area: float | None,
) -> Decimal | None:
    """Calculate price per m² from price and area."""
    if price_amount and area and area > 0:
        return Decimal(str(round(float(price_amount) / area, 2)))
    return None


def _normalize_whitespace(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(str(value).split())
    return normalized or None


def _truncate_text(value: str | None, max_length: int) -> str | None:
    normalized = _normalize_whitespace(value)
    if normalized is None:
        return None
    return normalized[:max_length]


def _normalize_description_text(value: str | None) -> str | None:
    """Build a cleaned listing description while keeping the raw text untouched."""
    normalized = _normalize_whitespace(value)
    if not normalized:
        return None


    normalized = _CLEAN_DESC_PREFIX_PATTERN.sub("", normalized)
    normalized = _CLEAN_DESC_PUNCT_SPACES.sub(r"\1", normalized)
    normalized = _CLEAN_DESC_MISSING_SPACES.sub(r"\1 \2", normalized)
    normalized = _MULTIPLE_SPACES_PATTERN.sub(" ", normalized).strip()
    return normalized or None


def _looks_like_bad_address_fragment(value: str | None) -> bool:
    normalized = _normalize_whitespace(value)
    if not normalized:
        return False
    if len(normalized) > 100:
        return True
    sentence_markers = (". ", "!", "?", ":", " é ", " foi ", " com ")
    return any(marker in normalized.lower() for marker in sentence_markers)


def _normalize_habinedita_address(raw: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    district = _truncate_text(raw.get("district"), 100)
    county = _truncate_text(raw.get("county"), 100)
    parish = _truncate_text(raw.get("parish"), 100)

    if _looks_like_bad_address_fragment(parish):
        parish = None

    location = _normalize_whitespace(raw.get("location"))
    if location:
        parts = [part.strip() for part in location.split(",") if part.strip()]
        if not district and parts:
            district = _truncate_text(parts[0], 100)
        if not county and len(parts) > 1:
            county = _truncate_text(parts[1], 100)

    return district, county, parish


# ═══════════════════════════════════════════════════════════
# Dispatcher Registration
# ═══════════════════════════════════════════════════════════

_PARTNER_NORMALIZERS: dict[str, Callable[[dict[str, Any]], PropertySchema]] = {}


def partner_normalizer(key: str) -> Callable:
    """Register a normalizer function in the dispatcher table."""
    def decorator(fn: Callable[[dict[str, Any]], PropertySchema]) -> Callable:
        _PARTNER_NORMALIZERS[key] = fn
        return fn
    return decorator


# ═══════════════════════════════════════════════════════════
# Shared Normalizer Helpers
# ═══════════════════════════════════════════════════════════

_NOT_SET = object()  # sentinel — distinguishes "not provided" from None

_BUSINESS_TYPE_RENT_KEYWORDS = ("arrend", "arrendar", "arrendamento", "rent", "rental", "aluguer")
_BUSINESS_TYPE_TRESPASSE_KEYWORDS = ("trespasse", "trespass")
_BUSINESS_TYPE_SALE_KEYWORDS = ("venda", "vender", "sale", "sell", "comprar", "buy")


_SALE_SIGNALS = ("venda", "for-sale", "for sale", "comprar", "/buy", "-sale-", "à venda", "a-venda")
_RENT_HEAD_SIGNALS = ("arrend", "alug", "for-rent", "for rent", "to-let", "to let", "-rent-", "/rent", "rental", "para-arrendar")
_RENT_TEXT_PHRASES = (
    "for rent", "to rent", "para arrendamento", "para arrendar", "long term rent",
    "long-term rental", "per month", "/month", "monthly rent",
)


def _infer_business_type(raw: dict[str, Any], *, url_hint: str | None = None) -> str:
    """Infer 'sale', 'rent', or 'trespasse' from raw payload fields or an optional URL hint.

    Trespasse (business/goodwill transfer, distinct from selling the property
    itself) is checked first: it's a business type in its own right and must
    not fall through to 'sale' just because it isn't a rent keyword.
    """
    val = (raw.get("business_type") or raw.get("business_state") or "").lower()
    if any(w in val for w in _BUSINESS_TYPE_TRESPASSE_KEYWORDS):
        return "trespasse"
    if any(w in val for w in _BUSINESS_TYPE_RENT_KEYWORDS):
        return "rent"
    if url_hint:
        if "/Trespasse/" in url_hint:
            return "trespasse"
        if "/Arrendamento/" in url_hint:
            return "rent"
    # The source states a sale outright (eGO: "Venda", JSON-LD "goodrelations#Sell"): the text
    # heuristics below must not override it — a sale description can say "para arrendamento"
    # when pitching rental yield.
    if any(w in val for w in _BUSINESS_TYPE_SALE_KEYWORDS):
        return "sale"
    # Last resort — many sites (no dedicated business_type field, no URL hint)
    # only state it in the headline or description ("apartamento arrendado",
    # "para arrendamento", "renda mensal").
    text = " ".join(str(raw.get(k) or "") for k in ("title", "raw_description")).lower()
    if any(w in text for w in ("arrendad", "para arrendamento", "renda mensal", "/mês", "/mes", " por mês")):
        return "rent"

    # English / URL-slug rentals on generic sites (cascais-property.com,
    # algarve-property-agency.com were ingested as 'sale' with a monthly rent
    # as the "price"). A sale signal in the URL/title wins, so a sale listing
    # that merely mentions "rental potential" isn't flipped.
    head = f"{url_hint or ''} {raw.get('title') or ''}".lower()
    has_sale_signal = any(s in head for s in _SALE_SIGNALS)
    if not has_sale_signal:
        if any(s in head for s in _RENT_HEAD_SIGNALS):
            return "rent"
        desc = str(raw.get("raw_description") or "").lower()
        if any(p in desc for p in _RENT_TEXT_PHRASES):
            return "rent"
    return "sale"


def _infer_property_type_from_title(
    title: str | None,
    known_types: tuple[str, ...],
    *,
    startswith: bool = True,
) -> str | None:
    """Match the first known type against a listing title.

    Args:
        startswith: True  → title must begin with the type (strict, e.g. habinedita).
                    False → type may appear anywhere in the title (loose, e.g. habita).
    """
    if not title:
        return None
    lower = title.strip().lower()
    for pt in known_types:
        if lower.startswith(pt.lower()) if startswith else pt.lower() in lower:
            return pt
    return None

# ✅ Depois
def _price_amount_to_money(amount: Decimal | None) -> float | None:
    if amount is None:
        return None
    if amount == PRICE_ON_REQUEST:
        return None          # ← None, não "-"
    return float(amount)
def _build_base_schema(
    raw: dict[str, Any],
    *,
    source_partner: str,
    business_type: str,
    property_type: str | None,
    partner_id: str | None,
    address: Address,
    area_useful: float | None,
    area_gross: float | None,
    area_land: float | None,
    # Optional overrides — if omitted, values are read/computed from raw
    bedrooms: int | None | object = _NOT_SET,
    title: str | None | object = _NOT_SET,
    condition: str | None | object = _NOT_SET,
    floor: str | None = None,
    construction_year: int | None = None,
    seo: dict[str, Any] | None = None,
    advertiser: str | None = None,
    contacts: str | None = None,
    extra_flags: dict[str, Any] | None = None,
    raw_partner_payload: dict[str, Any] | None = None,
) -> PropertySchema:
    """Build a PropertySchema from pre-processed partner-specific values.

    All partner-specific parsing (address, business_type, property_type, …) must be
    resolved before calling this. This function owns only the logic that is identical
    across all partners.
    """
    if bedrooms is _NOT_SET:
        _b = parse_int(raw.get("bedrooms"))
        bedrooms = _b if _b is not None else typology_to_bedrooms(raw.get("typology"))

    if title is _NOT_SET:
        title = raw.get("title")

    # Closed vocabularies (core/vocabularies): the raw wording is still in raw_partner_payload.
    property_type = _canonical_property_type(property_type, source_partner)
    typology, typology_extra = normalize_typology(raw.get("typology"))

    if condition is _NOT_SET:
        condition = _normalize_whitespace(raw.get("condition"))

    price_amount, price_currency = parse_price(raw.get("price"), business_type=business_type)
    price_per_m2_amount = None

    if price_amount is not None and price_amount != PRICE_ON_REQUEST:
        price_per_m2_amount = calculate_price_per_m2(price_amount, area_gross or area_useful)
    raw_description = raw.get("raw_description")
    is_on_request = price_amount == PRICE_ON_REQUEST

    # Gaps the source left open, filled only from explicit phrases in the text
    # (the source's own value always wins).
    inferred = extract_attributes(f"{title or ''} . {raw_description or ''}", property_type)
    condition = condition or inferred.condition
    floor = floor or inferred.floor
    construction_year = construction_year or inferred.construction_year

    # Display-ready copy; `description` stays as the partner wrote it.
    description_clean = clean_description(raw_description, source_partner)

    media = _build_gallery(raw.get("images"), raw.get("alt_texts"), raw.get("image_sizes"))

    # Official codes for the stated district / county / parish (text fields are left as scraped).
    geo = normalize_geo(address.region, address.city, address.area)

    # Coordinates are only ever the ones the source page declared (see utils/coordinates).
    latitude, longitude = parse_coordinates(raw.get("latitude"), raw.get("longitude"))

    return PropertySchema(
        partner_id=partner_id,
        source_partner=source_partner,
        source_url=raw.get("url"),
        title=title,  # type: ignore[arg-type]
        business_type=business_type,
        property_type=property_type,
        condition=condition,  # type: ignore[arg-type]
        typology=typology,
        typology_extra=typology_extra,
        bedrooms=bedrooms,  # type: ignore[arg-type]
        bathrooms=parse_int(raw.get("bathrooms")),
        floor=floor,
        construction_year=construction_year,
        price=Money(amount=_price_amount_to_money(price_amount), currency=price_currency),
        price_on_request=is_on_request,
        price_per_m2=Money(
            amount=float(price_per_m2_amount) if price_per_m2_amount else None,
            currency=price_currency,
        ) if price_per_m2_amount else None,
        area_useful_m2=area_useful,
        area_gross_m2=area_gross,
        area_land_m2=area_land,
        address=address,
        latitude=latitude,
        longitude=longitude,
        location_precision="exact" if latitude is not None else None,
        district_code=geo.district_code,
        county_code=geo.county_code,
        parish_code=geo.parish_code,
        media=media,
        features=ListingFlags(
            # Parsers are inconsistent about the key prefix — the feature keyword
            # scan emits "garage", but some site parsers emit "has_garage". Accept
            # both so a feature is never silently dropped in normalization.
            has_garage=_first_known(parse_bool(raw.get("garage") or raw.get("has_garage")), inferred.flags.get("garage")),
            has_elevator=_first_known(parse_bool(raw.get("elevator") or raw.get("has_elevator")), inferred.flags.get("elevator")),
            has_balcony=_first_known(parse_bool(raw.get("balcony") or raw.get("has_balcony")), inferred.flags.get("balcony")),
            has_air_conditioning=_first_known(parse_bool(raw.get("air_conditioning") or raw.get("has_air_conditioning")), inferred.flags.get("air_conditioning")),
            has_pool=_first_known(parse_bool(raw.get("swimming_pool") or raw.get("has_pool") or raw.get("pool")), inferred.flags.get("pool")),
            has_garden=_first_known(parse_bool(raw.get("garden") or raw.get("has_garden")), inferred.flags.get("garden")),
            **(extra_flags or {}),
        ),
        descriptions={k: v for k, v in {
            "raw": raw_description,
            "pt": _normalize_description_text(raw_description),
            "clean": description_clean,
        }.items() if v},
        description_quality_score=score_description(description_clean),
        seo=seo or None,
        energy_certificate=normalize_energy_certificate(
            raw.get("energy_certificate"),
            property_type,
        ),
        advertiser=advertiser,
        contacts=contacts,
        raw_partner_payload=raw_partner_payload if raw_partner_payload is not None else raw,
    )


# ═══════════════════════════════════════════════════════════
# EGO RealEstate Platform
# ═══════════════════════════════════════════════════════════

_EGO_PROPERTY_TYPES = (
    "Moradia Geminada", "Moradia", "Apartamento", "Loja",
    "Escritório", "Armazém", "Terreno", "Garagem", "Lote", "Quintal", "Quinta",
)


def _normalize_ego_address(raw: dict[str, Any]) -> tuple[Address, str | None]:
    """Build an Address from an EGO RealEstate platform payload.

    EGO location field uses ">" as the hierarchy delimiter, e.g.:
        "District > County > Parish"  (3-part)
        "County > Parish"             (2-part)
    Explicit district/county/parish keys take priority when present.

    Returns:
        (Address, region_fallback) where region_fallback equals city when no
        explicit district is available (EGO often omits the district level).
    """
    # 1. Extração base obtida dos seletores específicos do parser (Ex: o HTML do EscolhaCerta)
    region = _truncate_text(raw.get("district") or None, 100)
    city = _truncate_text(raw.get("county") or None, 100)
    area_parish = _truncate_text(raw.get("parish") or None, 100)
    location_raw = _normalize_whitespace(raw.get("location") or "") or ""

    # Se a extração direta falhar mas tivermos uma string de localização unificada
    if location_raw:
        if ">" in location_raw:
            # Fluxo padrão EGO: Separação por ">"
            parts = [p.strip() for p in location_raw.split(">") if p.strip()]
            if len(parts) >= 3:
                region = region or _truncate_text(parts[0], 100)
                city = city or _truncate_text(parts[1], 100)
                if not area_parish:
                    area_parish = _truncate_text(parts[-1], 100)
            else:
                city = city or _truncate_text(parts[0], 100)
                if len(parts) > 1 and not area_parish:
                    area_parish = _truncate_text(parts[-1], 100)
        else:
            # 2. ALGORITMO FALLBACK: Para padrões com vírgulas comuns em Portugal: "Freguesia, Concelho, Distrito"
            parts = [p.strip() for p in location_raw.split(",") if p.strip()]
            
            if len(parts) >= 3:
                # Se tiver 3 ou mais partes, assume de trás para a frente: [..., Freguesia, Concelho, Distrito]
                region = region or _truncate_text(parts[-1], 100)
                city = city or _truncate_text(parts[-2], 100)
                area_parish = area_parish or _truncate_text(parts[-3], 100)
            elif len(parts) == 2:
                # Se tiver apenas 2 partes, assume: [Concelho, Distrito]
                region = region or _truncate_text(parts[-1], 100)
                city = city or _truncate_text(parts[-2], 100)
            elif len(parts) == 1:
                # Se for texto único isolado, assume-se como distrito e concelho temporários
                region = region or _truncate_text(parts[0], 100)
                city = city or _truncate_text(parts[0], 100)

    # EGO frequentemente omite o distrito — fall back para o nível de concelho (city) como região se necessário
    region_for_schema = region or city

    return Address(
        country="Portugal",
        region=region_for_schema,
        city=city,
        area=area_parish,
        full_address=_truncate_text(location_raw, 500) or None,
    ), region_for_schema

def normalize_ego_platform_payload(raw: dict[str, Any], source_partner: str) -> PropertySchema:
    """Normalize an EGO RealEstate platform payload into canonical PropertySchema.

    Shared by all EGO-based partners (t2mais1, imobiliariaprp, escolhacerta, ...).
    """
    useful_area = parse_area(raw.get("area") or raw.get("useful_area"))
    gross_area = parse_area(raw.get("gross_area"))

    # EGO injeta um prefixo de texto "Ref. " — removemos aqui
    partner_id: str | None = raw.get("property_id") or raw.get("reference")
    if partner_id and isinstance(partner_id, str):
        partner_id = _EGO_REF_PATTERN.sub("", partner_id).strip() or None
         
    raw_property_type = raw.get("property_type") or raw.get("natureza")
    property_type = _normalize_whitespace(raw_property_type) if raw_property_type else None
         
    # 2. O FALLBACK SÓ ENTRA EM AÇÃO SE O CORE REALMENTE FALHAR (ex: se o HTML não tiver a tabela de detalhes)
    if not property_type:
        title = raw.get("title") or ""
        property_type = _infer_property_type_from_title(title, _EGO_PROPERTY_TYPES)
    
    # Fallback secundário baseado em tokens de tipologia (T3/V4) no título
    if not property_type:
        title = raw.get("title") or ""
        if re.search(r"\bT\d+\b", title, re.IGNORECASE):
            property_type = "Apartamento"
        elif re.search(r"\bV\d+\b", title, re.IGNORECASE):
            property_type = "Moradia"

    address, _ = _normalize_ego_address(raw)

    return _build_base_schema(
        raw,
        source_partner=source_partner,
        business_type=_infer_business_type(raw),
        property_type=property_type,
        partner_id=partner_id,
        address=address,
        area_useful=useful_area,
        area_gross=gross_area,
        area_land=parse_area(raw.get("land_area")),
        floor=raw.get("floor"),
        construction_year=parse_int(raw.get("construction_year")),
        advertiser=_normalize_whitespace(raw.get("advertiser")) or None,
        contacts=_normalize_whitespace(raw.get("contacts")) or None,
    )

# ═══════════════════════════════════════════════════════════
# Partner Normalizers
# ═══════════════════════════════════════════════════════════

@partner_normalizer("pearls")
def normalize_pearls_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw Pearls of Portugal payload into canonical PropertySchema."""
    return _build_base_schema(
        raw,
        source_partner="pearls",
        business_type=_infer_business_type(raw),
        property_type=raw.get("property_type"),
        partner_id=raw.get("property_id") or raw.get("reference"),
        address=Address(
            country="Portugal",
            region=raw.get("district"),
            city=raw.get("county"),
            area=raw.get("parish"),
        ),
        area_useful=parse_area(raw.get("useful_area")),
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
        floor=raw.get("floor"),
        construction_year=parse_int(raw.get("construction_year")),
        advertiser=raw.get("advertiser"),
        contacts=raw.get("contacts"),
    )

_HABINEDITA_PROPERTY_TYPES = (
    "Moradia Geminada", "Moradia", "Apartamento", "Loja",
    "Escritório", "Armazém", "Terreno", "Garagem", "Quintal",
)


@partner_normalizer("habinedita")
def normalize_habinedita_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw Habinédita payload into canonical PropertySchema."""
    district, county, parish = _normalize_habinedita_address(raw)
    condition = _normalize_whitespace(raw.get("condition"))

    is_new_construction: bool | None = None
    if condition and any(m in condition.lower() for m in ("novo", "new", "constru", "em planta")):
        is_new_construction = True

    seo = {k: v for k, v in {
        "page_title": raw.get("page_title"),
        "meta_description": raw.get("meta_description"),
        "headers": raw.get("headers"),
    }.items() if v}

    return _build_base_schema(
        raw,
        source_partner="habinedita",
        business_type=_infer_business_type(raw),
        property_type=(
            raw.get("property_type")
            or _infer_property_type_from_title(raw.get("title"), _HABINEDITA_PROPERTY_TYPES)
        ),
        partner_id=raw.get("property_id"),
        address=Address(
            country="Portugal",
            region=district,
            city=county,
            area=parish,
            full_address=_truncate_text(raw.get("full_address"), 500),
        ),
        area_useful=parse_area(raw.get("useful_area")),
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
        condition=condition,
        floor=raw.get("floor"),
        construction_year=parse_int(raw.get("construction_year")),
        seo=seo or None,
        advertiser=raw.get("advertiser"),
        contacts=raw.get("contacts"),
        extra_flags={"is_new_construction": is_new_construction} if is_new_construction is not None else None,
    )

_HABITA_PROPERTY_TYPES = (
    "Moradia Geminada", "Moradia", "Apartamento", "Loja",
    "Escritório", "Armazém", "Terreno", "Garagem",
)


@partner_normalizer("habita")
def normalize_habita_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw Habita payload into canonical PropertySchema."""
    location = _normalize_whitespace(raw.get("location") or "") or ""

    # Prefer explicit selector values; fall back to parsing the location string
    region: str | None = raw.get("district") or None
    city: str | None = raw.get("county") or None
    area_parish: str | None = raw.get("parish") or None

    if not region and not city:
        if "," in location:
            parts = [p.strip() for p in location.split(",")]
            region = parts[0] or None
            city = parts[-1] or None
        elif ">" in location:
            parts = [p.strip() for p in location.split(">")]
            if len(parts) >= 3:
                region = parts[0] or None
                city = parts[1] or None
                area_parish = area_parish or (parts[-1] or None)
            else:
                city = parts[0] or None
                if len(parts) > 1:
                    area_parish = area_parish or (parts[-1] or None)
        else:
            city = location or None
    elif not city and location:
        if ">" in location:
            parts = [p.strip() for p in location.split(">")]
            if len(parts) >= 3:
                region = parts[0] or None
                city = parts[1] or None
                area_parish = area_parish or (parts[-1] or None)
            else:
                city = parts[0] or None
                if len(parts) > 1:
                    area_parish = area_parish or (parts[-1] or None)
        else:
            city = location or None

    return _build_base_schema(
        raw,
        source_partner="habita",
        business_type=_infer_business_type(raw),
        property_type=(
            raw.get("property_type")
            or _infer_property_type_from_title(raw.get("title"), _HABITA_PROPERTY_TYPES, startswith=False)
        ),
        partner_id=raw.get("property_id"),
        address=Address(
            country="Portugal",
            region=region,
            city=city,
            area=area_parish,
            full_address=_truncate_text(location, 500) or None,
        ),
        area_useful=parse_area(raw.get("useful_area")),
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
    )


@partner_normalizer("brightmangroup_pt")
def normalize_brightmangroup_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw Brightman Group payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "brightmangroup_pt")


@partner_normalizer("t2mais1")
def normalize_t2mais1_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw T2+1 (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "t2mais1")


@partner_normalizer("imobiliariaprp")
def normalize_imobiliariaprp_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize an Imobiliária PRP (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "imobiliariaprp")


@partner_normalizer("escolhacerta")
def normalize_escolhacerta_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize an Escolha Certa (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "escolhacerta")


@partner_normalizer("sottomayor")
def normalize_sottomayor_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a Sottomayor Properties (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "sottomayor")


@partner_normalizer("bassolioporto")
def normalize_bassolioporto_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a Bassoli Oporto (EGO RealEstate platform) payload into canonical PropertySchema."""
    schema = normalize_ego_platform_payload(raw, "bassolioporto")
    # On plots the site fills "Área útil" with the buildable (PIP) area, not a habitable one.
    if (schema.property_type or "").strip().lower() == "terreno":
        schema = schema.model_copy(update={"area_useful_m2": None})
    return schema


# ═══════════════════════════════════════════════════════════
# Kyero feed partners (see feed_service.kyero_property_to_raw)
# ═══════════════════════════════════════════════════════════

def normalize_kyero_payload(raw: dict[str, Any], source_partner: str) -> PropertySchema:
    """Normalize a Kyero feed entry into the canonical PropertySchema.

    Shared by every partner that publishes a Kyero XML feed. The feed has no useful area,
    no parish and usually no coordinates, so those stay empty unless the source states them.
    """
    return _build_base_schema(
        raw,
        source_partner=source_partner,
        business_type=_infer_business_type(raw),
        property_type=raw.get("property_type"),
        partner_id=raw.get("property_id"),
        address=Address(
            country="Portugal",
            region=_truncate_text(raw.get("district"), 100),
            city=_truncate_text(raw.get("county"), 100),
            area=_truncate_text(raw.get("parish"), 100),
            full_address=_truncate_text(raw.get("location"), 500) or None,
        ),
        area_useful=None,
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
    )


@partner_normalizer("d31")
def normalize_d31_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a D31 (Madeira, Kyero feed) entry into canonical PropertySchema."""
    return normalize_kyero_payload(raw, "d31")


# ═══════════════════════════════════════════════════════════
# Imo Atlântico Normalizer
# ═══════════════════════════════════════════════════════════

@partner_normalizer("imoantlantico")
def normalize_imo_atlantico_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw IMO Atlântico payload into the canonical PropertySchema."""
    property_type = _normalize_whitespace(raw.get("property_type"))
    title = _normalize_whitespace(raw.get("title"))
    business_type = _infer_business_type(raw)

    if not property_type and title:
        property_type = _infer_property_type_from_title(title, ("Moradia", "Apartamento", "Terreno"), startswith=False)

    address = Address(
        country="Portugal",
        region=_normalize_whitespace(raw.get("district")),
        city=_normalize_whitespace(raw.get("county")),
        area=_normalize_whitespace(raw.get("parish")),
        full_address=_truncate_text(raw.get("location"), 500),
    )

    return _build_base_schema(
        raw,
        source_partner="imoantlantico",
        business_type=business_type,
        property_type=property_type,
        partner_id=_normalize_whitespace(raw.get("property_id")) or None,
        address=address,
        area_useful=parse_area(raw.get("area") or raw.get("useful_area")),
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
        bedrooms=typology_to_bedrooms(raw.get("typology")) or parse_int(raw.get("bedrooms")),
        title=title,
        construction_year=parse_int(raw.get("construction_year")),
        advertiser=_normalize_whitespace(raw.get("advertiser")) or None,
        contacts=_normalize_whitespace(raw.get("contacts")) or None,
    )
@partner_normalizer("barcelcasa")
def normalize_barcelcasa_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a Barcelcasa Imobiliária (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "barcelcasa")


@partner_normalizer("sunpoint")
def normalize_sunpoint_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a Sunpoint Properties (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "sunpoint")

@partner_normalizer("casa10_pt")
def normalize_casa10_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a casa10_pt Properties (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "casa10_pt")
@partner_normalizer("entreparedes")
def normalize_entreparedes_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a entreparedes Properties (EGO RealEstate platform) payload into canonical PropertySchema."""
    return normalize_ego_platform_payload(raw, "entreparedes")

@partner_normalizer("realkey")
def normalize_realkey_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw Realkey (Centralimo platform) payload into canonical PropertySchema."""
    source_url = raw.get("url") or ""
    useful_area = parse_area(raw.get("useful_area"))
    gross_area = parse_area(raw.get("gross_area"))
    location_raw = _normalize_whitespace(raw.get("location") or "") or ""

    # Partner ID: "#property-id" emits "Referência: 1308" — strip the label prefix
    partner_id_raw = raw.get("property_id") or ""
    partner_id = re.sub(r"^[^:]+:\s*", "", partner_id_raw).strip() or None

    # Title: h1.property-title embeds location inside a <small> — strip it
    title_full = (raw.get("title") or "").strip()
    clean_title = title_full.replace(location_raw, "").strip() if location_raw and location_raw in title_full else title_full

    # Condition: "Estado: Em construção" — strip the label prefix, store on raw_payload
    condition_raw = raw.get("condition") or ""
    condition = re.sub(r"^[^:]+:\s*", "", condition_raw).strip() or None

    # Centralimo has no typology field — bedrooms must be inferred from the title
    bedrooms = parse_int(raw.get("bedrooms"))
    if bedrooms is None:
        bedrooms = typology_to_bedrooms(clean_title or raw.get("title"))

    # Typology: infer from title when not scraped directly
    typology = raw.get("typology")
    if not typology and clean_title:
        typ_match = re.search(r"\b([TV]\d+)\b", clean_title, re.IGNORECASE)
        if typ_match:
            typology = typ_match.group(1).upper()

    # Location: prefer URL path (most reliable) then fall back to location field
    # URL pattern: /Imovel/{business_type}/{property_type}/{district}/{county}/{parish}/{id}
    region: str | None = None
    city: str | None = None
    area_parish: str | None = None
    # url_match = re.search(
    #     r"/Imovel/[^/]+/[^/]+/([^/?#]+)/([^/?#]+)/([^/?#]+)/\d+",
    #     source_url,
    # )
    url_match = _URL_LOCATION_PATTERN.search(source_url)
    if url_match:
        region = url_match.group(1).replace("-", " ")  # district
        city = url_match.group(2).replace("-", " ")    # county
        area_parish = url_match.group(3).replace("-", " ")  # parish
    elif "," in location_raw:
        parts = [p.strip() for p in location_raw.split(",")]
        area_parish = parts[0] or None
        city = parts[-1] or None
    else:
        city = location_raw or None

    return _build_base_schema(
        raw,
        source_partner="realkey",
        business_type=_infer_business_type(raw, url_hint=source_url),
        property_type=raw.get("property_type"),
        partner_id=partner_id,
        address=Address(
            country="Portugal",
            region=region,
            city=city,
            area=area_parish,
            full_address=_truncate_text(location_raw, 500) or None,
        ),
        area_useful=useful_area,
        area_gross=gross_area,
        area_land=parse_area(raw.get("land_area")),
        condition=condition,
        construction_year=parse_int(raw.get("construction_year")),
        bedrooms=bedrooms,
        title=clean_title or None,
        raw_partner_payload={**raw, "condition": condition, "typology": typology} if (condition or typology) else None,
    )

_MYSQUARE_URL_ID_RE = re.compile(r"_(\d+)/?(?:[?#].*)?$")


def _mysquare_id_from_url(url: str | None) -> str | None:
    """mysquare listing URLs end in ``..._<id>/`` — the page has no reference field."""
    m = _MYSQUARE_URL_ID_RE.search(url or "")
    return m.group(1) if m else None


@partner_normalizer("mysquare")
def normalize_mysquare_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw mysquare payload into canonical PropertySchema."""
    district, county, parish = _normalize_habinedita_address(raw)
    condition = _normalize_whitespace(raw.get("condition"))

    is_new_construction: bool | None = None
    if condition and any(m in condition.lower() for m in ("novo", "new", "constru", "em planta")):
        is_new_construction = True

    seo = {k: v for k, v in {
        "page_title": raw.get("page_title"),
        "meta_description": raw.get("meta_description"),
        "headers": raw.get("headers"),
    }.items() if v}

    # The gallery links point at ximocrm's resizing proxy (WebP); the full-size
    # JPEG is the address encoded in the link.
    raw = {**raw, "images": [ximo_original_url(u) for u in raw.get("images") or []]}

    return _build_base_schema(
        raw,
        source_partner="mysquare",
        business_type=_infer_business_type(raw),
        property_type=(
            raw.get("property_type")
            or _infer_property_type_from_title(raw.get("title"), _HABINEDITA_PROPERTY_TYPES)
        ),
        partner_id=raw.get("property_id") or _mysquare_id_from_url(raw.get("url")),
        address=Address(
            country="Portugal",
            region=district,
            city=county,
            area=parish,
            full_address=_truncate_text(raw.get("full_address"), 500),
        ),
        area_useful=parse_area(raw.get("area") or raw.get("useful_area")),
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
        condition=condition,
        floor=raw.get("floor"),
        construction_year=parse_int(raw.get("construction_year")),
        seo=seo or None,
        advertiser=raw.get("advertiser"),
        contacts=raw.get("contacts"),
        extra_flags={"is_new_construction": is_new_construction} if is_new_construction is not None else None,
    )


# ═══════════════════════════════════════════════════════════
# B&P Real Estate (bpaproperty.com, Algarve)
# ═══════════════════════════════════════════════════════════

_BPA_URL_TYPE_PATTERN = re.compile(r"/property/([a-z0-9-]+)/", re.IGNORECASE)


def _bpa_property_type_from_url(url: str | None) -> str | None:
    """Derive the property type from the URL slug (e.g. '/property/townhouse/...').

    More reliable than parsing the title ("N Bedroom {Type} in ...") since
    non-residential types (Plot, Garage, Business, Investment Package) have
    no bedroom count and don't follow that title pattern at all.
    """
    if not url:
        return None
    match = _BPA_URL_TYPE_PATTERN.search(url)
    if not match:
        return None
    return match.group(1).replace("-", " ").title()


@partner_normalizer("bpaproperty")
def normalize_bpaproperty_payload(raw: dict[str, Any]) -> PropertySchema:
    """Normalize a raw B&P Real Estate (Algarve, Lagos) payload into canonical PropertySchema.

    BPA sells exclusively in the western Algarve (Lagos, Monchique, Portimão,
    Vila do Bispo concelhos) — all within the Faro district, which the site
    itself has no field for, so it's a fixed constant here. The site is
    sale-only (no rentals), confirmed by every listing's JSON-LD
    `listingStatus: "ForSale"`.
    """
    source_url = raw.get("url") or ""
    location_raw = _normalize_whitespace(raw.get("location") or "") or ""

    county: str | None = None
    parish: str | None = None
    if location_raw:
        parts = [p.strip() for p in location_raw.split(",") if p.strip()]
        if parts:
            county = _truncate_text(parts[-1], 100)
            if len(parts) > 1:
                parish = _truncate_text(", ".join(parts[:-1]), 100)

    # "Ref: BPA5646" — strip the label prefix, same pattern as realkey/centralimo.
    partner_id_raw = raw.get("property_id") or ""
    partner_id = re.sub(r"^[^:]+:\s*", "", partner_id_raw).strip() or None

    property_type = raw.get("property_type") or _bpa_property_type_from_url(source_url)

    return _build_base_schema(
        raw,
        source_partner="bpaproperty",
        business_type="sale",
        property_type=property_type,
        partner_id=partner_id,
        address=Address(
            country="Portugal",
            region="Faro",
            city=county,
            area=parish,
            full_address=_truncate_text(location_raw, 500) or None,
        ),
        area_useful=None,
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
        construction_year=parse_int(raw.get("construction_year")),
    )


def normalize_partner_payload(raw: dict[str, Any], partner: str) -> PropertySchema:
    """Dispatch normalization to the appropriate partner normalizer."""
    normalizer = _PARTNER_NORMALIZERS.get(partner)
    if not normalizer:
        raise ValueError(f"No normalizer registered for partner: '{partner}'")
    return normalizer(raw)


# ═══════════════════════════════════════════════════════════
# Generic normalizer — for sites with no dedicated partner config
# ═══════════════════════════════════════════════════════════

_GENERIC_PROPERTY_TYPES = (
    "Moradia Geminada", "Moradia", "Apartamento", "Loja", "Escritório",
    "Armazém", "Terreno", "Garagem", "Quintinha", "Quinta", "Prédio",
    "Lote", "Duplex", "Estúdio", "Penthouse", "Villa", "House", "Apartment",
)


def _generic_address_from_raw(raw: dict[str, Any]) -> Address:
    """Best-effort Address for a site without a dedicated normalizer.

    Prefers explicit district/county/parish keys (from JSON-LD address parts or
    the selector suggester); otherwise splits a free-form `location` string,
    assuming a "parish, county, district" or "county, district" ordering as is
    common on Portuguese sites.
    """
    region = _truncate_text(raw.get("district"), 100)
    city = _truncate_text(raw.get("county"), 100)
    parish = _truncate_text(raw.get("parish"), 100)

    location_raw = _normalize_whitespace(raw.get("location") or "") or ""
    if location_raw and not (region and city):
        parts = [p.strip() for p in re.split(r"[>,]", location_raw) if p.strip()]
        if len(parts) >= 3:
            region = region or _truncate_text(parts[-1], 100)
            city = city or _truncate_text(parts[-2], 100)
            parish = parish or _truncate_text(parts[-3], 100)
        elif len(parts) == 2:
            region = region or _truncate_text(parts[-1], 100)
            city = city or _truncate_text(parts[-2], 100)
        elif len(parts) == 1:
            city = city or _truncate_text(parts[0], 100)

    return Address(
        country="Portugal",
        region=region or city,  # many sites omit the district level
        city=city,
        area=parish,
        full_address=_truncate_text(location_raw, 500) or None,
    )


def normalize_generic_payload(raw: dict[str, Any], source_partner: str) -> PropertySchema:
    """Normalize a raw payload from an unconfigured site into canonical PropertySchema.

    Used by the /ingest endpoint's generic path. Leans entirely on the shared
    `_build_base_schema` core plus best-effort address/property_type resolution —
    no site-specific quirks. `source_partner` must already be a valid slug
    (e.g. 'generic_realkey_pt').
    """
    title = _normalize_whitespace(raw.get("title"))
    property_type = _normalize_whitespace(raw.get("property_type"))
    if not property_type and title:
        property_type = _infer_property_type_from_title(
            title, _GENERIC_PROPERTY_TYPES, startswith=False
        )

    # Infer typology (T3 / V4) from the title when not scraped — many sites put it
    # only in the headline. _build_base_schema then derives bedrooms from it.
    if not raw.get("typology") and title:
        typ_match = _TYPOLOGY_PATTERN.search(title)
        if typ_match:
            raw = {**raw, "typology": typ_match.group(0).upper()}

    partner_id = _normalize_whitespace(raw.get("property_id") or raw.get("reference"))
    if partner_id:
        partner_id = re.sub(r"^[^:]+:\s*", "", partner_id).strip() or None

    business_type = _infer_business_type(raw, url_hint=raw.get("url"))
    if business_type == "sale" and (raw.get("typology") or parse_int(raw.get("bedrooms"))):
        # A house/apartment "for sale" at under 15k EUR is a monthly rent that
        # nothing on the page labelled as such (cascais-property.com: 6000,
        # algarve-property-agency.com: 1900 — both ingested as 'sale').
        _amount, _cur = parse_price(raw.get("price"), business_type="sale")
        if _amount is not None and _amount != PRICE_ON_REQUEST and _amount < Decimal("15000"):
            business_type = "rent"

    return _build_base_schema(
        raw,
        source_partner=source_partner,
        business_type=business_type,
        property_type=property_type,
        partner_id=partner_id,
        address=_generic_address_from_raw(raw),
        area_useful=parse_area(raw.get("area") or raw.get("useful_area")),
        area_gross=parse_area(raw.get("gross_area")),
        area_land=parse_area(raw.get("land_area")),
        title=title,
        condition=_normalize_whitespace(raw.get("condition")),
        floor=raw.get("floor"),
        construction_year=parse_int(raw.get("construction_year")),
        advertiser=_normalize_whitespace(raw.get("advertiser")) or None,
        contacts=_normalize_whitespace(raw.get("contacts")) or None,
    )


# ───────── PropertySchema → DB model fields ─────────

def schema_to_listing_dict(schema: PropertySchema, scrape_job_id: UUID | None = None) -> dict[str, Any]:
    """Convert a canonical PropertySchema to a dict suitable for creating a Listing ORM model."""
    listing_dict = {
        "partner_id": schema.partner_id,
        "source_partner": schema.source_partner,
        "source_url": str(schema.source_url) if schema.source_url else None,
        "title": schema.title,
        "business_type": schema.business_type,
        "property_type": schema.property_type,
        "condition": schema.condition,
        "typology": schema.typology,
        "typology_extra": schema.typology_extra,
        "bedrooms": schema.bedrooms,
        "bathrooms": schema.bathrooms,
        "floor": schema.floor,
        "price_amount": Decimal(str(schema.price.amount)) if schema.price.amount else None,
        "price_currency": schema.price.currency or "EUR",
        "price_per_m2": Decimal(str(schema.price_per_m2.amount)) if schema.price_per_m2 and schema.price_per_m2.amount else None,
        "price_on_request": schema.price_on_request,
        "area_useful_m2": schema.area_useful_m2,
        "area_gross_m2": schema.area_gross_m2,
        "area_land_m2": schema.area_land_m2,
        "district": schema.address.region,
        "county": schema.address.city,
        "parish": schema.address.area,
        "full_address": schema.address.full_address,
        "latitude": schema.latitude,
        "longitude": schema.longitude,
        "district_code": schema.district_code,
        "county_code": schema.county_code,
        "parish_code": schema.parish_code,
        "location_precision": schema.location_precision,
        "has_garage": schema.features.has_garage,
        "has_elevator": schema.features.has_elevator,
        "has_balcony": schema.features.has_balcony,
        "has_air_conditioning": schema.features.has_air_conditioning,
        "has_pool": schema.features.has_pool,
        "has_garden": schema.features.has_garden,
        "energy_certificate": schema.energy_certificate,
        "construction_year": schema.construction_year,
        "advertiser": schema.advertiser,
        "contacts": schema.contacts,
        "raw_description": schema.descriptions.get("raw"),
        "description": schema.descriptions.get("pt"),
        "description_clean": schema.descriptions.get("clean"),
        "description_quality_score": schema.description_quality_score,
        "page_title": schema.seo.get("page_title") if schema.seo else None,
        "headers": schema.seo.get("headers") if schema.seo else None,
        "meta_description": schema.seo.get("meta_description") if schema.seo else None,
        "raw_payload": schema.raw_partner_payload,
        "scrape_job_id": scrape_job_id,
    }

    for field, max_length in _LISTING_STRING_LIMITS.items():
        listing_dict[field] = _truncate_text(listing_dict.get(field), max_length)

    return listing_dict
