import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.crawlers.types import AtsDetectionResult, RawJobCandidate
from app.db import Base
from app.models import CrawledJob
from app.schemas import CompanySyncItem, CrawlTriggerRequest
from app.services.company_service import sync_companies
from app.services.crawl_orchestrator import (
    InMemoryAiBudgetTracker,
    create_crawl_batch,
    execute_crawl_batch,
)
from app.workers.arq_worker import scheduled_stale_crawl_job


def test_nightly_schedule_window_gmt7():
    settings = Settings(
        scheduled_crawl_timezone="Asia/Ho_Chi_Minh",
        scheduled_crawl_start_hour=1,
        scheduled_crawl_end_hour=6,
    )
    assert settings.schedule_window_label == "01:00-06:00 Asia/Ho_Chi_Minh"

    # 17:59 UTC == 00:59 GMT+7 -> outside
    assert settings.is_within_schedule_window(datetime(2026, 12, 8, 17, 59, tzinfo=UTC)) is False
    # 18:00 UTC == 01:00 GMT+7 -> inside
    assert settings.is_within_schedule_window(datetime(2026, 12, 8, 18, 0, tzinfo=UTC)) is True
    # 22:59 UTC == 05:59 GMT+7 -> inside
    assert settings.is_within_schedule_window(datetime(2026, 12, 8, 22, 59, tzinfo=UTC)) is True
    # 23:00 UTC == 06:00 GMT+7 -> outside (exclusive end)
    assert settings.is_within_schedule_window(datetime(2026, 12, 8, 23, 0, tzinfo=UTC)) is False
    # 03:00 UTC == 10:00 GMT+7 -> daytime, outside
    assert settings.is_within_schedule_window(datetime(2026, 12, 8, 3, 0, tzinfo=UTC)) is False

    # Wrap-around overnight window (23:00 -> 04:00 GMT+7)
    wrap_settings = Settings(
        scheduled_crawl_timezone="Asia/Ho_Chi_Minh",
        scheduled_crawl_start_hour=23,
        scheduled_crawl_end_hour=4,
    )
    assert wrap_settings.is_within_schedule_window(datetime(2026, 12, 8, 16, 30, tzinfo=UTC)) is True  # 23:30 GMT+7
    assert wrap_settings.is_within_schedule_window(datetime(2026, 12, 8, 20, 30, tzinfo=UTC)) is True  # 03:30 GMT+7
    assert wrap_settings.is_within_schedule_window(datetime(2026, 12, 8, 21, 0, tzinfo=UTC)) is False  # 04:00 GMT+7

    # 24/7 mode (start == end)
    always = Settings(
        scheduled_crawl_timezone="Asia/Ho_Chi_Minh",
        scheduled_crawl_start_hour=0,
        scheduled_crawl_end_hour=0,
    )
    assert always.is_within_schedule_window(datetime(2026, 12, 8, 5, 0, tzinfo=UTC)) is True


async def test_concurrent_batch_runs_in_parallel_and_aggregates_atomically(tmp_path: Path):
    db_file = tmp_path / "concurrent_test.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    settings = Settings(
        app_env="test",
        crawler_api_key="test-key",
        database_url=f"sqlite+aiosqlite:///{db_file}",
        openai_api_key="",
        crawl_concurrency=5,
        daily_ai_search_cap=400,
    )

    active = 0
    peak_active = 0

    class SlowParallelAtsClient:
        async def detect_ats(self, canonical_domain: str | None, website: str | None = None):
            assert canonical_domain is not None
            return AtsDetectionResult(provider="LEVER", slug=canonical_domain.split(".")[0])

        async def fetch_jobs(self, provider: str, slug: str, canonical_domain: str | None = None):
            nonlocal active, peak_active
            active += 1
            peak_active = max(peak_active, active)
            try:
                await asyncio.sleep(0.15)
            finally:
                active -= 1
            return [
                RawJobCandidate(
                    job_title=f"Senior Backend Engineer ({slug})",
                    job_url=f"https://jobs.lever.co/{slug}/backend-1",
                    jd_source="Lever",
                    crawl_method="ATS_API",
                    job_description=(
                        f"Build scalable Python and PostgreSQL distributed backend services remotely for {slug}. " * 4
                    ),
                    location="Remote",
                    work_type="Remote",
                    external_native_id=f"lv:{slug}:backend-1",
                    jd_completeness="FULL",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Lever board {slug}",
                    source_prefix="lv",
                )
            ]

    try:
        companies = [
            CompanySyncItem(
                company_id=f"lead-{i}",
                company_name=f"Parallel Co {i}",
                website=f"https://parallel{i}.io",
            )
            for i in range(1, 6)
        ]

        async with factory() as session:
            await sync_companies(session, companies)
            batch = await create_crawl_batch(
                session,
                CrawlTriggerRequest(company_ids=[f"lead-{i}" for i in range(1, 6)], mode="ATS_FIRST", force=True),
                settings,
            )

            started = time.perf_counter()
            done_batch = await execute_crawl_batch(
                session,
                batch.id,
                settings=settings,
                session_factory=factory,
                ats_client=SlowParallelAtsClient(),  # type: ignore[arg-type]
                budget_tracker=InMemoryAiBudgetTracker(),
            )
            elapsed = time.perf_counter() - started

            assert done_batch is not None
            assert done_batch.status == "COMPLETED"
            assert done_batch.companies_total == 5
            assert done_batch.companies_done == 5
            assert done_batch.companies_failed == 0
            assert done_batch.ats_hits == 5
            assert done_batch.jobs_discovered == 5
            assert done_batch.jobs_imported == 5
            assert peak_active >= 4
            assert elapsed < 0.65

            jobs = list((await session.execute(select(CrawledJob))).scalars().all())
            assert len(jobs) == 5
    finally:
        await engine.dispose()


async def test_scheduled_stale_crawl_respects_enabled_and_window():
    disabled = Settings(scheduled_crawl_enabled=False)
    res_disabled = await scheduled_stale_crawl_job({}, settings_override=disabled)
    assert res_disabled["skipped"] is True
    assert res_disabled["reason"] == "SCHEDULED_CRAWL_ENABLED=false"

    # Pick a 1-hour window guaranteed to NOT contain the current local hour
    now_local_hour = datetime.now(UTC).astimezone(Settings().schedule_tzinfo()).hour
    other_start = (now_local_hour + 3) % 24
    other_end = (other_start + 1) % 24
    outside = Settings(
        scheduled_crawl_enabled=True,
        scheduled_crawl_timezone="Asia/Ho_Chi_Minh",
        scheduled_crawl_start_hour=other_start,
        scheduled_crawl_end_hour=other_end,
    )
    res_outside = await scheduled_stale_crawl_job({}, settings_override=outside)
    assert res_outside["skipped"] is True
    assert res_outside["reason"] == "outside_schedule_window"
