import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from arq import create_pool, cron
from arq.connections import RedisSettings
from redis.asyncio import Redis

from app.config import Settings, get_settings
from app.db import close_engine, get_session_factory
from app.schemas import CrawlTriggerRequest
from app.services.crawl_orchestrator import (
    create_crawl_batch,
    execute_crawl_batch,
    recover_stale_running_batches,
)
from app.services.job_dedup_service import close_stale_unseen_jobs

logger = logging.getLogger(__name__)

SCHEDULED_LOCK_KEY = "txcrawler:scheduled_crawl_lock"
SCHEDULED_LOCK_TTL_SECONDS = 1700
STALE_CLOSE_LOCK_KEY = "txcrawler:stale_close_lock"
STALE_CLOSE_LOCK_TTL_SECONDS = 3000

_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


async def run_crawl_batch_job(ctx: dict[str, Any], batch_id: str) -> dict[str, Any]:
    """ARQ background task executing a CrawlBatch end-to-end with configured concurrency."""
    settings = get_settings()
    factory = get_session_factory()
    async with factory() as session:
        batch = await execute_crawl_batch(
            session, batch_id, settings=settings, session_factory=factory
        )
        if batch is None:
            return {"batch_id": batch_id, "status": "NOT_FOUND"}
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "companies_done": batch.companies_done,
            "jobs_imported": batch.jobs_imported,
            "jobs_updated": batch.jobs_updated,
        }


async def _acquire_schedule_lock(redis_url: str, token: str) -> bool:
    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        acquired = await client.set(
            SCHEDULED_LOCK_KEY, token, nx=True, ex=SCHEDULED_LOCK_TTL_SECONDS
        )
        return bool(acquired)
    except Exception as exc:
        logger.warning("Redis schedule lock unavailable, proceeding without lock: %s", exc)
        return True
    finally:
        await client.aclose()


async def _release_schedule_lock(redis_url: str, token: str) -> None:
    client = Redis.from_url(redis_url, decode_responses=True)
    try:
        await client.eval(_RELEASE_LOCK_LUA, 1, SCHEDULED_LOCK_KEY, token)
    except Exception:
        pass
    finally:
        await client.aclose()


async def scheduled_stale_crawl_job(
    ctx: dict[str, Any],
    *,
    settings_override: Settings | None = None,
) -> dict[str, Any]:
    """
    30-minute ARQ cron that crawls stale companies during the configured nightly window
    (default 01:00-06:00 Asia/Ho_Chi_Minh, 50 companies/tick, 5-way concurrent).
    """
    settings = settings_override or get_settings()
    if not settings.scheduled_crawl_enabled:
        return {"skipped": True, "reason": "SCHEDULED_CRAWL_ENABLED=false"}

    if not settings.is_within_schedule_window():
        return {
            "skipped": True,
            "reason": "outside_schedule_window",
            "window": settings.schedule_window_label,
        }

    lock_token = str(uuid.uuid4())
    if not await _acquire_schedule_lock(settings.redis_url, lock_token):
        logger.info("Skipping scheduled crawl tick: previous nightly batch still running")
        return {"skipped": True, "reason": "previous_scheduled_batch_running"}

    try:
        factory = get_session_factory()
        async with factory() as session:
            req = CrawlTriggerRequest(
                all_stale=True,
                mode=settings.resolved_schedule_mode,  # type: ignore[arg-type]
            )
            batch = await create_crawl_batch(
                session,
                req,
                settings,
                trigger_type="SCHEDULED",
                max_companies=settings.scheduled_crawl_batch_size,
            )
            if batch.companies_total == 0:
                return {"skipped": True, "reason": "no_stale_companies", "batch_id": batch.id}

            logger.info(
                "Starting nightly scheduled batch %s (%d stale companies, mode=%s, concurrency=%d)",
                batch.id,
                batch.companies_total,
                settings.resolved_schedule_mode,
                settings.crawl_concurrency,
            )
            await execute_crawl_batch(
                session, batch.id, settings=settings, session_factory=factory
            )
            return {
                "batch_id": batch.id,
                "status": batch.status,
                "companies_done": batch.companies_done,
                "jobs_imported": batch.jobs_imported,
                "jobs_updated": batch.jobs_updated,
            }
    finally:
        await _release_schedule_lock(settings.redis_url, lock_token)


async def close_stale_unseen_jobs_task(
    ctx: dict[str, Any],
    *,
    settings_override: Settings | None = None,
    now_override: datetime | None = None,
    force_run: bool = False,
) -> dict[str, Any]:
    """
    Runs at the end of the nightly schedule window (hour == scheduled_crawl_end_hour in local TZ)
    and closes OPEN jobs whose `last_seen_at` is older than `stale_job_max_unseen_days` (default 14).
    """
    settings = settings_override or get_settings()
    ref = now_override or datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)

    local_hour = ref.astimezone(settings.schedule_tzinfo()).hour
    if not force_run and local_hour != settings.scheduled_crawl_end_hour:
        return {"skipped": True, "reason": "not_end_of_window", "local_hour": local_hour}

    lock_token = str(uuid.uuid4())
    client = Redis.from_url(settings.redis_url, decode_responses=True)
    acquired = True
    try:
        acquired = bool(
            await client.set(STALE_CLOSE_LOCK_KEY, lock_token, nx=True, ex=STALE_CLOSE_LOCK_TTL_SECONDS)
        )
    except Exception as exc:
        logger.warning("Redis stale-close lock unavailable: %s", exc)
    finally:
        await client.aclose()

    if not acquired:
        return {"skipped": True, "reason": "stale_close_lock_busy"}

    try:
        factory = get_session_factory()
        async with factory() as session:
            closed = await close_stale_unseen_jobs(session, settings, now=ref)
            if closed:
                logger.info(
                    "Closed %d stale OPEN job(s) unseen for > %d days",
                    closed,
                    settings.stale_job_max_unseen_days,
                )
            return {"closed": closed, "max_unseen_days": settings.stale_job_max_unseen_days}
    finally:
        rel = Redis.from_url(settings.redis_url, decode_responses=True)
        try:
            await rel.eval(_RELEASE_LOCK_LUA, 1, STALE_CLOSE_LOCK_KEY, lock_token)
        except Exception:
            pass
        finally:
            await rel.aclose()


async def enqueue_crawl_batch(batch_id: str, settings: Settings | None = None) -> None:
    """Enqueue a CrawlBatch onto Redis for the ARQ worker to process asynchronously."""
    cfg = settings or get_settings()
    pool = await create_pool(RedisSettings.from_dsn(cfg.redis_url))
    try:
        await pool.enqueue_job("run_crawl_batch_job", batch_id)
    finally:
        await pool.aclose()


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    try:
        factory = get_session_factory()
        async with factory() as session:
            recovered = await recover_stale_running_batches(session, max_age_minutes=60)
            if recovered:
                logger.warning("Recovered %d stale RUNNING crawl batch(es) on startup", recovered)
    except Exception as exc:
        logger.warning("Startup stale-batch recovery skipped: %s", exc)
    logger.info(
        "ARQ crawler worker started (concurrency=%d, nightly_enabled=%s, window=%s, batch_size=%d, daily_cap=%d)",
        settings.crawl_concurrency,
        settings.scheduled_crawl_enabled,
        settings.schedule_window_label,
        settings.scheduled_crawl_batch_size,
        settings.daily_ai_search_cap,
    )


async def shutdown(ctx: dict[str, Any]) -> None:
    await close_engine()
    logger.info("ARQ crawler worker stopped")


class WorkerSettings:
    functions = [run_crawl_batch_job, close_stale_unseen_jobs_task]
    # Check every 30 min; instant no-op outside SCHEDULED_CRAWL_START_HOUR..END_HOUR (GMT+7).
    # Stale unseen closer checks at :05 each hour and runs once at SCHEDULED_CRAWL_END_HOUR (default 06:05 GMT+7).
    cron_jobs = [
        cron(scheduled_stale_crawl_job, minute={0, 30}),
        cron(close_stale_unseen_jobs_task, minute={5}),
    ]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 4
    job_timeout = 3600  # 60 minutes per batch
