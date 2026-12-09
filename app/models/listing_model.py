"""Listing SQLAlchemy model — strongly typed real estate listing."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    JSON,
    Numeric,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

if TYPE_CHECKING:
    from app.models.media_model import MediaAsset
    from app.models.price_history_model import PriceHistory


class Listing(Base):
    __tablename__ = "listings"

    # Primary key
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    # Source identification
    partner_id: Mapped[str | None] = mapped_column(String(255), comment="ID on the original site (e.g. REF-12345)")
    source_partner: Mapped[str] = mapped_column(String(50), index=True, comment="pearls")
    source_url: Mapped[str | None] = mapped_column(String(2048), unique=True, comment="Original listing URL (deduplication)")

    # Basic info
    title: Mapped[str | None] = mapped_column(String(500))
    business_type: Mapped[str | None] = mapped_column(String(20), comment="sale, rent, trespasse")
    property_type: Mapped[str | None] = mapped_column(String(50), comment="apartment, house, land, etc.")
    condition: Mapped[str | None] = mapped_column(String(50), comment="New, Used, Renovated, Novo, Usado, etc.")
    typology: Mapped[str | None] = mapped_column(String(10), comment="T0, T1, T2, T3, etc.")
    typology_extra: Mapped[str | None] = mapped_column(String(5), comment="Extra rooms of a T1+1 style typology, e.g. +1")
    bedrooms: Mapped[int | None] = mapped_column(Integer)
    bathrooms: Mapped[int | None] = mapped_column(Integer)
    floor: Mapped[str | None] = mapped_column(String(20))

    # Financial
    price_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), comment="Price in numeric form")
    price_currency: Mapped[str | None] = mapped_column(String(3), default="EUR")
    price_per_m2: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))

    # Areas
    area_useful_m2: Mapped[float | None] = mapped_column(Float)
    area_gross_m2: Mapped[float | None] = mapped_column(Float)
    area_land_m2: Mapped[float | None] = mapped_column(Float)

    # Location
    district: Mapped[str | None] = mapped_column(String(100), index=True)
    county: Mapped[str | None] = mapped_column(String(100), index=True)
    parish: Mapped[str | None] = mapped_column(String(100))
    full_address: Mapped[str | None] = mapped_column(String(500))
    # Official codes (INE/DGT): district = DD, county/DICO = DDCC, parish/DICOFRE = DDCCFF
    district_code: Mapped[str | None] = mapped_column(String(2), index=True)
    county_code: Mapped[str | None] = mapped_column(String(4), index=True)
    parish_code: Mapped[str | None] = mapped_column(String(6), index=True)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    location_precision: Mapped[str | None] = mapped_column(
        String(10), comment="exact | parish | county — None when there are no coordinates"
    )

    # Features (boolean flags)
    has_garage: Mapped[bool | None] = mapped_column(Boolean)
    has_elevator: Mapped[bool | None] = mapped_column(Boolean)
    has_balcony: Mapped[bool | None] = mapped_column(Boolean)
    has_air_conditioning: Mapped[bool | None] = mapped_column(Boolean)
    has_pool: Mapped[bool | None] = mapped_column(Boolean)
    has_garden: Mapped[bool | None] = mapped_column(Boolean)

    # Building info
    energy_certificate: Mapped[str | None] = mapped_column(String(50), comment="A+, A, B, B-, C, D, E, F, Isento")
    construction_year: Mapped[int | None] = mapped_column(Integer)

    # Contact
    advertiser: Mapped[str | None] = mapped_column(String(255))
    contacts: Mapped[str | None] = mapped_column(String(500))

    # Descriptions
    raw_description: Mapped[str | None] = mapped_column(Text, comment="Original unmodified description")
    description: Mapped[str | None] = mapped_column(Text, comment="Cleaned description")
    description_clean: Mapped[str | None] = mapped_column(
        Text, comment="Display-ready description: agency boilerplate removed, formatting repaired"
    )
    enriched_translations: Mapped[dict[str, Any] | None] = mapped_column(
        JSON(none_as_null=True),
        nullable=True,
        comment="AI-generated SEO content per locale: {pt: {title, description, meta_description}, en: {...}, ...}",
    )
    description_quality_score: Mapped[int | None] = mapped_column(Integer, comment="0-100 quality score")
    meta_description: Mapped[str | None] = mapped_column(Text)

    # SEO
    page_title: Mapped[str | None] = mapped_column(String(500))
    headers: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), comment="Structured headers as JSON array")

    # Raw payload
    raw_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), comment="Complete original payload")

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Lifecycle: `removed` rows are kept (history, price history, reactivation)
    # but hidden from list endpoints by default. `last_seen_at` moves on every
    # crawl visit; `updated_at` only when the content (or status) changes.
    status: Mapped[str] = mapped_column(
        String(10), default="active", server_default="active", nullable=False, index=True,
        comment="active | removed",
    )
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # SHA-256 of the normalised content fields + gallery URLs (see utils/content_hash).
    # updated_at only moves when this changes.
    content_hash: Mapped[str | None] = mapped_column(String(64))

    # AI copy bookkeeping. ai_input_hash is the hash of the prompt inputs (utils/ai_input_hash) the stored
    # enriched_translations were written from; a mismatch means the copy is stale. The failure columns drive
    # the retry backoff so a listing the model keeps failing on is not retried every night forever.
    ai_input_hash: Mapped[str | None] = mapped_column(String(64))
    ai_enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ai_failed_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    ai_last_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ai_last_error: Mapped[str | None] = mapped_column(Text)

    # Foreign key to scrape job
    scrape_job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)

    # Full-text search vector (PostgreSQL tsvector)
    # Created via migration with a generated column or trigger
    search_vector: Mapped[str | None] = mapped_column(
        TSVECTOR().with_variant(Text(), "sqlite"),
        nullable=True,
        comment="Full-text search tsvector — managed by DB trigger",
    )
    price_on_request: Mapped[bool] = mapped_column(Boolean, default=False, nullable=True)

    # Relationships
    media_assets: Mapped[list["MediaAsset"]] = relationship(
        back_populates="listing", cascade="all, delete-orphan", lazy="raise", order_by="MediaAsset.position"
    )
    price_history: Mapped[list["PriceHistory"]] = relationship(back_populates="listing", cascade="all, delete-orphan", lazy="raise")

    # Indexes
    __table_args__ = (
        Index("ix_listings_property_type", "property_type"),
        Index("ix_listings_typology", "typology"),
        Index("ix_listings_price_amount", "price_amount"),
        Index("ix_listings_area_useful_m2", "area_useful_m2"),
        Index("ix_listings_source_partner_partner_id", "source_partner", "partner_id"),
        Index("ix_listings_created_at", "created_at"),
        Index("ix_listings_updated_at_id", "updated_at", "id"),  # contract v2 keyset pagination
    )

    def __repr__(self) -> str:
        return f"<Listing(id={self.id}, title='{self.title}', source={self.source_partner})>"
