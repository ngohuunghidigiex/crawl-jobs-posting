from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db_session
from app.schemas import CompanyDetailItem, CompanySyncRequest, CompanySyncResponse
from app.security import verify_api_key
from app.services.company_service import list_companies, sync_companies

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
