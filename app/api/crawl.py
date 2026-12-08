from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db_session, get_session_factory
from app.models import CrawlBatch
from app.schemas import CrawlBatchResponse, CrawlTriggerRequest
from app.security import verify_api_key
from app.services.crawl_orchestrator import (
    create_crawl_batch,
    execute_crawl_batch,
    get_batch_response,
)
from app.workers.arq_worker import enqueue_crawl_batch

router = APIRouter(
    prefix="/api/v1/crawl",
    tags=["Crawl"],
    dependencies=[Depends(verify_api_key)],
)


@router.post(
    "/trigger",
    response_model=CrawlBatchResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def trigger_crawl_endpoint(
    payload: CrawlTriggerRequest,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> CrawlBatchResponse:
    """Create a crawl batch and enqueue it to the ARQ background worker (or run inline if requested)."""
    if not payload.all_stale and not payload.company_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide either company_ids or all_stale=true",
        )

    batch = await create_crawl_batch(session, payload, settings, trigger_type="API_MANUAL")

    if batch.companies_total > 0:
        if payload.run_inline:
            bind = session.get_bind()
            sf = get_session_factory() if bind is not None and bind.dialect.name != "sqlite" else None
            await execute_crawl_batch(session, batch.id, settings=settings, session_factory=sf)
        else:
            try:
                await enqueue_crawl_batch(batch.id, settings=settings)
            except Exception as exc:
                batch.status = "FAILED"
                batch.error_message = f"Failed to enqueue batch to Redis/ARQ: {exc}"
                await session.commit()
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Background worker queue (Redis) is unavailable",
                ) from exc

    resp = await get_batch_response(session, batch.id, include_tasks=True)
    assert resp is not None
    return resp


@router.get("/batches", response_model=list[CrawlBatchResponse])
async def list_batches_endpoint(
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db_session),
) -> list[CrawlBatchResponse]:
    rows = list(
        (
            await session.execute(
                select(CrawlBatch).order_by(CrawlBatch.created_at.desc()).limit(limit)
            )
        )
        .scalars()
        .all()
    )
    results: list[CrawlBatchResponse] = []
    for row in rows:
        item = await get_batch_response(session, row.id, include_tasks=False)
        if item is not None:
            results.append(item)
    return results


@router.get("/batches/{batch_id}", response_model=CrawlBatchResponse)
async def get_batch_endpoint(
    batch_id: str,
    session: AsyncSession = Depends(get_db_session),
) -> CrawlBatchResponse:
    resp = await get_batch_response(session, batch_id, include_tasks=True)
    if resp is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Crawl batch not found")
    return resp
