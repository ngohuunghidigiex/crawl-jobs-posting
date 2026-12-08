from fastapi import APIRouter, Depends
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db_session
from app.schemas import HealthResponse
from app.services.crawl_orchestrator import RedisAiBudgetTracker

router = APIRouter(tags=["Health"])


@router.get("/health", response_model=HealthResponse)
async def health_check(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HealthResponse:
    db_status = "ok"
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:
        db_status = f"error: {exc.__class__.__name__}"

    redis_status = "ok"
    used_today = 0
    try:
        redis = Redis.from_url(settings.redis_url, decode_responses=True)
        try:
            await redis.ping()
        finally:
            await redis.aclose()
        used_today = await RedisAiBudgetTracker(
            settings.redis_url, tz=settings.schedule_tzinfo()
        ).get_used_today()
    except Exception as exc:
        redis_status = f"unavailable: {exc.__class__.__name__}"

    overall = "ok" if db_status == "ok" and redis_status == "ok" else "degraded"
    return HealthResponse(
        status=overall,
        database=db_status,
        redis=redis_status,
        openai_configured=bool(settings.openai_api_key.strip()),
        ai_mode=settings.resolved_ai_mode,
        search_provider=settings.active_search_provider,
        allowed_work_types=sorted(settings.allowed_work_type_set),
        crawl_concurrency=settings.crawl_concurrency,
        daily_ai_search_cap=settings.daily_ai_search_cap,
        daily_ai_search_used=used_today,
        scheduled_crawl_enabled=settings.scheduled_crawl_enabled,
        scheduled_crawl_mode=settings.resolved_schedule_mode,
        scheduled_crawl_window=settings.schedule_window_label,
        scheduled_crawl_batch_size=settings.scheduled_crawl_batch_size,
        within_schedule_window=settings.is_within_schedule_window(),
    )
