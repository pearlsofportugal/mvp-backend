"""Listings API router — full CRUD with filtering, pagination, sorting, stats.
/api/v1/listings"""
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.vocabularies import PROPERTY_TYPES, valid_typologies
from app.api.deps import get_db, listing_filter_params
from app.api.responses import ERROR_RESPONSES, ok
from app.schemas.base_schema import ApiResponse
from app.schemas.listing_change_schema import ListingChangeRead
from app.schemas.listing_schema import (
    DuplicatesResponse,
    ListingCreate,
    ListingDetailRead,
    ListingStats,
    ListingUpdate,
    PaginatedDetailResponse,
    PaginatedResponse,
)
from app.schemas.listing_search_schema import ListingSearchResponse
from app.services.listing_change_service import list_changes
from app.services.listing_service import MAX_DETAIL_PAGE_SIZE, SORT_FIELDS, ListingService

router = APIRouter()


@router.get(
    "",
    response_model=ApiResponse[PaginatedResponse | PaginatedDetailResponse],
    responses=ERROR_RESPONSES,
    operation_id="list_listings",
)
async def list_listings(
    request: Request,
    db: AsyncSession = Depends(get_db),
    filters: dict = Depends(listing_filter_params),
    is_enriched: bool | None = Query(None, description="Filter by AI enrichment status."),
    sort_by: str = Query("created_at", json_schema_extra={"enum": list(SORT_FIELDS.keys())}),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    include: str | None = Query(
        None,
        pattern="^detail$",
        description="`detail` returns each item as the full detail record (media_assets, price_history, "
        f"description…) so a client can sync a page in one call. Limited to page_size <= {MAX_DETAIL_PAGE_SIZE}.",
    ),
):
    """List listings with filtering, sorting, and pagination."""
    include_detail = include == "detail"
    if include_detail and page_size > MAX_DETAIL_PAGE_SIZE:
        raise HTTPException(
            status_code=422,
            detail=f"page_size must be <= {MAX_DETAIL_PAGE_SIZE} when include=detail",
        )
    filter_kwargs = {**filters, "is_enriched": is_enriched}
    paginated, meta = await ListingService.get_all_listings(
        db, filter_kwargs, sort_by, sort_order, page, page_size, include_detail=include_detail
    )
    return ok(paginated, "Listings listed successfully", request, meta=meta)
@router.get(
    "/source-partners",
    response_model=ApiResponse[list[str]],
    responses=ERROR_RESPONSES,
    operation_id="list_source_partners",
)
async def list_source_partners(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    partners = await ListingService.get_source_partners(db)
    return ok(partners, "Source partners listed successfully", request)

@router.get(
    "/vocabularies",
    response_model=ApiResponse[dict[str, list[str]]],
    responses=ERROR_RESPONSES,
    operation_id="listing_vocabularies",
)
async def listing_vocabularies(request: Request):
    """The closed sets `property_type` and `typology` are normalised to."""
    return ok(
        {"property_type": list(PROPERTY_TYPES), "typology": valid_typologies()},
        "Vocabularies listed successfully",
        request,
    )


@router.get(
    "/selector",
    response_model=ApiResponse[ListingSearchResponse],
    responses=ERROR_RESPONSES,
    operation_id="selector_listings",
)
async def selector_listings(
    request: Request,
    db: AsyncSession = Depends(get_db),
    q: str | None = Query(None),
    source_partner: str | None = Query(None),
    is_enriched: bool | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Lightweight listing picker for the selector UI."""
    results, meta = await ListingService.search_listings(db, q, source_partner, is_enriched, page, page_size)
    return ok(results, "Listings found", request, meta=meta)


@router.get(
    "/stats",
    response_model=ApiResponse[ListingStats],
    responses=ERROR_RESPONSES,
    operation_id="listing_stats",
)
async def listing_stats(
    request: Request,
    db: AsyncSession = Depends(get_db),
    source_partner: str | None = Query(None),
    scrape_job_id: UUID | None = Query(None),
):
    """Aggregated listing statistics."""
    stats = await ListingService.get_stats(db, source_partner, scrape_job_id)
    return ok(stats, "Listing stats retrieved successfully", request)


@router.get(
    "/duplicates",
    response_model=ApiResponse[DuplicatesResponse],
    responses=ERROR_RESPONSES,
    operation_id="detect_duplicates",
)
async def detect_duplicates(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
):
    """Detect duplicate listings by source_url."""
    duplicates, meta = await ListingService.get_duplicates(db, page, page_size)
    return ok(duplicates, "Duplicates detected successfully", request, meta=meta)


@router.get(
    "/changes",
    response_model=ApiResponse[list[ListingChangeRead]],
    responses=ERROR_RESPONSES,
    operation_id="list_listing_changes",
)
async def list_listing_changes(
    request: Request,
    db: AsyncSession = Depends(get_db),
    since: datetime | None = Query(None, description="Only changes recorded after this moment (ISO 8601)."),
    scrape_job_id: UUID | None = Query(None, description="Only what one scrape run did."),
    listing_id: UUID | None = Query(None, description="The history of one listing."),
    source_partner: str | None = Query(None),
    change_type: Literal["new", "changed", "reactivated", "removed"] | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    """Listings that scrapes added, changed, brought back or removed, newest first."""
    changes, meta = await list_changes(
        db,
        since=since,
        scrape_job_id=scrape_job_id,
        listing_id=listing_id,
        source_partner=source_partner,
        change_type=change_type,
        page=page,
        page_size=page_size,
    )
    return ok(changes, "Listing changes listed successfully", request, meta=meta)


# ════════════════════════════════════════════════════════════════
#  DYNAMIC ROUTES — /{listing_id} must come LAST
# ════════════════════════════════════════════════════════════════
@router.get(
    "/{listing_id}",
    response_model=ApiResponse[ListingDetailRead],
    responses=ERROR_RESPONSES,
    operation_id="get_listing",
)
async def get_listing(
    listing_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Get a single listing by ID."""
    listing = await ListingService.get_listing_by_id(db, listing_id)
    return ok(ListingDetailRead.model_validate(listing), "Listing retrieved successfully", request)


@router.post(
    "",
    response_model=ApiResponse[ListingDetailRead],
    status_code=201,
    responses={**ERROR_RESPONSES, 409: {"model": ApiResponse, "description": "Listing with this source_url already exists."}},
    operation_id="create_listing",
)
async def create_listing(
    payload: ListingCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Create a new listing manually."""
    listing = await ListingService.create_listing(db, payload)
    return ok(ListingDetailRead.model_validate(listing), "Listing created successfully", request)


@router.patch(
    "/{listing_id}",
    response_model=ApiResponse[ListingDetailRead],
    responses=ERROR_RESPONSES,
    operation_id="update_listing",
)
async def update_listing(
    listing_id: UUID,
    payload: ListingUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Partially update a listing."""
    listing = await ListingService.update_listing(db, listing_id, payload)
    return ok(ListingDetailRead.model_validate(listing), "Listing updated successfully", request)


@router.delete(
    "/{listing_id}",
    response_model=ApiResponse[None],
    status_code=200,
    responses=ERROR_RESPONSES,
    operation_id="delete_listing",
)
async def delete_listing(
    listing_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Delete a listing (hard delete — cascades to media_assets and price_history)."""
    await ListingService.delete_listing(db, listing_id)
    return ok(None, "Listing deleted successfully", request)
