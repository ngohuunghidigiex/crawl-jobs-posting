import logging
from typing import Any

from arq import create_pool, cron
from arq.connections import RedisSettings

from app.config import Settings, get_settings
from app.db import close_engine, get_session_factory
from app.schemas import CrawlTriggerRequest
from app.services.crawl_orchestrator import create_crawl_batch, execute_crawl_batch

logger = logging.getLogger(__name__)


async def run_crawl_batch_job(ctx: dict[str, Any], batch_id: str) -> dict[str, Any]:
    """ARQ background task executing a CrawlBatch end-to-end."""
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        batch = await execute_crawl_batch(session, batch_id, settings=settings)
        if batch is None:
            return {"batch_id": batch_id, "status": "NOT_FOUND"}
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "companies_done": batch.companies_done,
            "jobs_imported": batch.jobs_imported,
            "jobs_updated": batch.jobs_updated,
        }


async def scheduled_stale_crawl_job(ctx: dict[str, Any]) -> dict[str, Any]:
    """Hourly ARQ cron that picks stale companies when SCHEDULED_CRAWL_ENABLED=true."""
    settings = get_settings()
    if not settings.scheduled_crawl_enabled:
        return {"skipped": True, "reason": "SCHEDULED_CRAWL_ENABLED=false"}

    factory = get_session_factory()
    async with factory() as session:
        req = CrawlTriggerRequest(all_stale=True, mode="ATS_FIRST")
        batch = await create_crawl_batch(
            session,
            req,
            settings,
            trigger_type="SCHEDULED",
            max_companies=settings.scheduled_crawl_batch_size,
        )
        if batch.companies_total == 0:
            return {"skipped": True, "reason": "no_stale_companies", "batch_id": batch.id}
        await execute_crawl_batch(session, batch.id, settings=settings)
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "companies_done": batch.companies_done,
            "jobs_imported": batch.jobs_imported,
        }


async def enqueue_crawl_batch(batch_id: str, settings: Settings | None = None) -> None:
    """Enqueue a CrawlBatch onto Redis for the ARQ worker to process asynchronously."""
    cfg = settings or get_settings()
    pool = await create_pool(RedisSettings.from_dsn(cfg.redis_url))
    try:
        await pool.enqueue_job("run_crawl_batch_job", batch_id)
    finally:
        await pool.aclose()


async def startup(ctx: dict[str, Any]) -> None:
    logging.basicConfig(level=get_settings().log_level)
    logger.info("ARQ crawler worker started")


async def shutdown(ctx: dict[str, Any]) -> None:
    await close_engine()
    logger.info("ARQ crawler worker stopped")


class WorkerSettings:
    functions = [run_crawl_batch_job]
    cron_jobs = [cron(scheduled_stale_crawl_job, minute=0)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 4
    job_timeout = 1800  # 30 minutes per batch
