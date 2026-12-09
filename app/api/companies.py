from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db_session
from app.schemas import (
    CompanyDeleteResponse,
    CompanyDetailItem,
    CompanySyncRequest,
    CompanySyncResponse,
)
from app.security import verify_api_key
from app.services.company_service import delete_company_mapping, list_companies, sync_companies

router = APIRouter(
    prefix="/api/v1/companies",
    tags=["Companies"],
    dependencies=[Depends(verify_api_key)],
)


@router.post("/sync", response_model=CompanySyncResponse)
async def sync_companies_endpoint(
    payload: CompanySyncRequest,
    session: AsyncSession = Depends(get_db_session),
) -> CompanySyncResponse:
    """Upsert TalentX companies into canonical deduplicated crawler entities."""
    return await sync_companies(session, payload.companies)


@router.get("", response_model=list[CompanyDetailItem])
async def list_companies_endpoint(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
) -> list[CompanyDetailItem]:
    """List deduplicated companies with cached ATS detection and open job counts."""
    return await list_companies(session, limit=limit, offset=offset)


@router.delete("/{company_id}", response_model=CompanyDeleteResponse)
async def delete_company_endpoint(
    company_id: str,
    session: AsyncSession = Depends(get_db_session),
) -> CompanyDeleteResponse:
    """Remove a TalentX company mapping (and cascade-delete its crawled jobs if no mappings remain)."""
    res = await delete_company_mapping(session, company_id)
    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Company mapping not found",
        )
    return res
