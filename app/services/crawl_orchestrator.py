import logging
from datetime import UTC, date, timedelta
from typing import Protocol

from redis.asyncio import Redis
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.crawlers.ats_client import DirectAtsClient
from app.crawlers.openai_web_search import OpenAiWebSearchProvider
from app.crawlers.safe_fetcher import SafeHttpFetcher
from app.crawlers.types import RawJobCandidate
from app.models import (
    CrawlBatch,
    CrawlerCompany,
    CrawlerCompanyMapping,
    CrawlTask,
    utc_now,
)
from app.schemas import CrawlBatchResponse, CrawlTaskResponse, CrawlTriggerRequest
from app.services.filter_service import FilterDecision, evaluate_job_candidate
from app.services.job_dedup_service import upsert_company_jobs

logger = logging.getLogger(__name__)

ATS_RECHECK_DAYS = 7


class AiBudgetTracker(Protocol):
    async def get_used_today(self) -> int: ...
    async def try_consume(self, cap: int) -> bool: ...


class RedisAiBudgetTracker:
    """Atomic daily counter in Redis protecting OpenAI web_search spend."""

    def __init__(self, redis_url: str) -> None:
        self.redis_url = redis_url

    @staticmethod
    def _today_key() -> str:
        return f"txcrawler:ai_search_calls:{date.today().isoformat()}"

    async def get_used_today(self) -> int:
        client = Redis.from_url(self.redis_url, decode_responses=True)
        try:
            val = await client.get(self._today_key())
            return int(val) if val else 0
        except Exception:
            return 0
        finally:
            await client.aclose()

    async def try_consume(self, cap: int) -> bool:
        if cap <= 0:
            return False
        client = Redis.from_url(self.redis_url, decode_responses=True)
        try:
            key = self._today_key()
            new_val = await client.incr(key)
            if new_val == 1:
                await client.expire(key, 60 * 60 * 36)
            if new_val > cap:
                await client.decr(key)
                return False
            return True
        except Exception as exc:
            logger.warning("Redis budget check unavailable, allowing bounded fallback: %s", exc)
            return True
        finally:
            await client.aclose()


class InMemoryAiBudgetTracker:
    """Deterministic budget tracker for unit tests and inline dev execution."""

    def __init__(self, initial_used: int = 0) -> None:
        self.used = initial_used

    async def get_used_today(self) -> int:
        return self.used

    async def try_consume(self, cap: int) -> bool:
        if cap <= 0 or self.used >= cap:
            return False
        self.used += 1
        return True


async def create_crawl_batch(
    session: AsyncSession,
    request: CrawlTriggerRequest,
    settings: Settings,
    *,
    trigger_type: str = "API_MANUAL",
    max_companies: int | None = None,
) -> CrawlBatch:
    """Resolve target canonical companies and create a queued CrawlBatch + CrawlTasks."""
    now = utc_now()
    cooldown_hours = (
        request.cooldown_hours
        if request.cooldown_hours is not None
        else settings.company_crawl_cooldown_hours
    )
    stale_cutoff = now - timedelta(hours=cooldown_hours)

    target_companies: list[CrawlerCompany] = []
    if request.all_stale:
        limit = max_companies or settings.scheduled_crawl_batch_size
        stmt = (
            select(CrawlerCompany)
            .where(
                or_(
                    CrawlerCompany.last_crawled_at.is_(None),
                    CrawlerCompany.last_crawled_at < stale_cutoff,
                )
            )
            .order_by(CrawlerCompany.last_crawled_at.asc().nullsfirst())
            .limit(limit)
        )
        target_companies = list((await session.execute(stmt)).scalars().all())
    elif request.company_ids:
        clean_ids = list(dict.fromkeys(cid.strip() for cid in request.company_ids if cid and cid.strip()))
        if clean_ids:
            mapping_stmt = select(CrawlerCompanyMapping.crawler_company_id).where(
                or_(
                    CrawlerCompanyMapping.company_id.in_(clean_ids),
                    CrawlerCompanyMapping.apollo_account_id.in_(clean_ids),
                    CrawlerCompanyMapping.apollo_organization_id.in_(clean_ids),
                )
            )
            canonical_ids = list(dict.fromkeys((await session.execute(mapping_stmt)).scalars().all()))
            if canonical_ids:
                comp_stmt = select(CrawlerCompany).where(CrawlerCompany.id.in_(canonical_ids))
                if not request.force and cooldown_hours > 0:
                    comp_stmt = comp_stmt.where(
                        or_(
                            CrawlerCompany.last_crawled_at.is_(None),
                            CrawlerCompany.last_crawled_at < stale_cutoff,
                        )
                    )
                target_companies = list((await session.execute(comp_stmt)).scalars().all())

    batch = CrawlBatch(
        trigger_type=trigger_type,
        mode=request.mode,
        status="COMPLETED" if not target_companies else "QUEUED",
        companies_total=len(target_companies),
        started_at=now if not target_companies else None,
        finished_at=now if not target_companies else None,
    )
    session.add(batch)
    await session.flush()

    for comp in target_companies:
        session.add(
            CrawlTask(
                batch_id=batch.id,
                crawler_company_id=comp.id,
                status="QUEUED",
            )
        )
    await session.commit()
    return batch


async def execute_crawl_batch(
    session: AsyncSession,
    batch_id: str,
    settings: Settings | None = None,
    *,
    ats_client: DirectAtsClient | None = None,
    openai_provider: OpenAiWebSearchProvider | None = None,
    budget_tracker: AiBudgetTracker | None = None,
) -> CrawlBatch | None:
    """Execute all QUEUED CrawlTasks inside a CrawlBatch, committing progress per company."""
    cfg = settings or get_settings()
    batch = await session.get(CrawlBatch, batch_id)
    if batch is None:
        logger.warning("CrawlBatch %s not found", batch_id)
        return None
    if batch.status in {"COMPLETED", "PARTIAL", "FAILED"}:
        return batch

    fetcher = SafeHttpFetcher(cfg)
    ats = ats_client or DirectAtsClient(fetcher)
    ai = openai_provider or OpenAiWebSearchProvider(cfg, fetcher=fetcher)
    budget = budget_tracker or RedisAiBudgetTracker(cfg.redis_url)

    batch.status = "RUNNING"
    batch.started_at = utc_now()
    await session.commit()

    tasks = list(
        (
            await session.execute(
                select(CrawlTask)
                .where(CrawlTask.batch_id == batch.id, CrawlTask.status == "QUEUED")
                .order_by(CrawlTask.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    for task in tasks:
        await _execute_single_task(session, batch, task, cfg, ats, ai, budget)

    batch.finished_at = utc_now()
    if batch.companies_total == 0:
        batch.status = "COMPLETED"
    elif batch.companies_failed == 0:
        batch.status = "COMPLETED"
    elif batch.companies_failed >= batch.companies_total:
        batch.status = "FAILED"
    else:
        batch.status = "PARTIAL"
    batch.updated_at = utc_now()
    await session.commit()
    return batch


async def _execute_single_task(
    session: AsyncSession,
    batch: CrawlBatch,
    task: CrawlTask,
    settings: Settings,
    ats: DirectAtsClient,
    ai: OpenAiWebSearchProvider,
    budget: AiBudgetTracker,
) -> None:
    company = await session.get(CrawlerCompany, task.crawler_company_id)
    if company is None:
        task.status = "FAILED"
        task.error_message = "CrawlerCompany record no longer exists"
        task.finished_at = utc_now()
        batch.companies_failed += 1
        batch.companies_done += 1
        await session.commit()
        return

    task.status = "RUNNING"
    task.started_at = utc_now()
    await session.commit()

    try:
        discovered: list[RawJobCandidate] = []
        source_succeeded = False

        # ---- Layer 1: Direct ATS ($0) ----
        ats_provider, ats_slug = await _resolve_or_detect_ats(company, ats)
        if ats_provider and ats_slug and ats_provider != "NONE":
            try:
                ats_jobs = await ats.fetch_jobs(ats_provider, ats_slug, company.canonical_domain)
                discovered.extend(ats_jobs)
                task.used_ats = True
                batch.ats_hits += 1
                source_succeeded = True
            except Exception as exc:
                logger.warning(
                    "Direct ATS fetch failed for %s (%s/%s): %s",
                    company.company_name,
                    ats_provider,
                    ats_slug,
                    exc,
                )

        # ---- Layer 2: OpenAI Web Search (multi-platform) ----
        should_run_ai = batch.mode == "ALL_PLATFORMS" or not discovered
        if should_run_ai and ai.is_configured:
            if await budget.try_consume(settings.daily_ai_search_cap):
                ai_jobs = await ai.discover_jobs(
                    company_name=company.company_name,
                    canonical_domain=company.canonical_domain,
                    website=company.website,
                    linkedin_url=company.linkedin_url,
                    linkedin_slug=company.linkedin_slug,
                    max_jobs=settings.max_jobs_per_company,
                )
                discovered.extend(ai_jobs)
                task.used_ai_search = True
                batch.ai_search_calls += 1
                source_succeeded = True
            elif not discovered:
                task.status = "SKIPPED_BUDGET"
                task.error_message = f"Daily OpenAI web_search cap ({settings.daily_ai_search_cap}) reached"
                task.finished_at = utc_now()
                company.last_crawl_status = "SKIPPED_BUDGET"
                company.last_crawl_error = task.error_message
                batch.companies_done += 1
                batch.companies_failed += 1
                await session.commit()
                return

        # ---- Layer 3: Filter (Tech + Remote/Hybrid + Freshness + Confidence) ----
        accepted: list[tuple[RawJobCandidate, FilterDecision]] = []
        filtered_out = 0
        for cand in discovered:
            decision = evaluate_job_candidate(cand, settings)
            if decision.accepted:
                accepted.append((cand, decision))
            else:
                filtered_out += 1

        # Prefer ATS FULL jobs before AI snippets so dedup & max_jobs_per_company keep the best records
        accepted.sort(
            key=lambda pair: (
                0 if pair[0].crawl_method == "ATS_API" else 1,
                0 if pair[0].jd_completeness == "FULL" else 1,
                0 if pair[1].work_type == "Remote" else 1,
                -len(pair[0].job_description),
            )
        )

        # ---- Layer 4: 3-Tier Cross-Platform Dedup + Persist ----
        # Only auto-close missing jobs on authoritative full ATS board runs (not partial web search results).
        stats = await upsert_company_jobs(
            session,
            company,
            accepted,
            settings,
            close_missing=task.used_ats and source_succeeded,
        )

        now = utc_now()
        task.status = "COMPLETED"
        task.jobs_discovered = len(discovered)
        task.jobs_imported = stats.imported
        task.jobs_updated = stats.updated
        task.jobs_skipped_dup = stats.skipped_dup
        task.jobs_filtered_out = filtered_out
        task.jobs_closed = stats.closed
        task.finished_at = now

        company.last_crawled_at = now
        company.last_crawl_status = "COMPLETED"
        company.last_crawl_error = None
        company.updated_at = now

        batch.companies_done += 1
        batch.jobs_discovered += task.jobs_discovered
        batch.jobs_imported += task.jobs_imported
        batch.jobs_updated += task.jobs_updated
        batch.jobs_skipped_dup += task.jobs_skipped_dup
        batch.jobs_filtered_out += task.jobs_filtered_out
        batch.jobs_closed += task.jobs_closed
        batch.updated_at = now
        await session.commit()

    except Exception as exc:
        logger.exception("Crawl task failed for company %s: %s", company.company_name, exc)
        now = utc_now()
        task.status = "FAILED"
        task.error_message = str(exc)[:2000]
        task.finished_at = now
        company.last_crawled_at = now
        company.last_crawl_status = "FAILED"
        company.last_crawl_error = task.error_message
        company.updated_at = now
        batch.companies_done += 1
        batch.companies_failed += 1
        batch.updated_at = now
        await session.commit()


async def _resolve_or_detect_ats(
    company: CrawlerCompany, ats: DirectAtsClient
) -> tuple[str | None, str | None]:
    now = utc_now()
    if company.ats_provider and company.ats_provider != "NONE" and company.ats_slug:
        return company.ats_provider, company.ats_slug

    # Skip re-probing NONE within ATS_RECHECK_DAYS
    if company.ats_provider == "NONE" and company.ats_checked_at is not None:
        checked = company.ats_checked_at
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=UTC)
        if now - checked < timedelta(days=ATS_RECHECK_DAYS):
            return None, None

    if not company.canonical_domain and not company.website:
        return None, None

    detected = await ats.detect_ats(company.canonical_domain, website=company.website)
    company.ats_checked_at = now
    if detected is not None:
        company.ats_provider = detected.provider
        company.ats_slug = detected.slug
        return detected.provider, detected.slug

    company.ats_provider = "NONE"
    company.ats_slug = None
    return None, None


async def get_batch_response(
    session: AsyncSession, batch_id: str, include_tasks: bool = True
) -> CrawlBatchResponse | None:
    batch = await session.get(CrawlBatch, batch_id)
    if batch is None:
        return None

    task_responses: list[CrawlTaskResponse] = []
    if include_tasks:
        tasks = list(
            (
                await session.execute(
                    select(CrawlTask)
                    .where(CrawlTask.batch_id == batch.id)
                    .order_by(CrawlTask.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        cids = [t.crawler_company_id for t in tasks]
        comp_map: dict[str, str] = {}
        mapping_ids: dict[str, list[str]] = {}
        if cids:
            comps = (
                await session.execute(
                    select(CrawlerCompany.id, CrawlerCompany.company_name).where(
                        CrawlerCompany.id.in_(cids)
                    )
                )
            ).all()
            comp_map = {row[0]: row[1] for row in comps}
            maps = (
                await session.execute(
                    select(
                        CrawlerCompanyMapping.crawler_company_id,
                        CrawlerCompanyMapping.company_id,
                    ).where(CrawlerCompanyMapping.crawler_company_id.in_(cids))
                )
            ).all()
            for ccid, cid in maps:
                mapping_ids.setdefault(ccid, []).append(cid)

        task_responses = [
            CrawlTaskResponse(
                id=t.id,
                crawler_company_id=t.crawler_company_id,
                company_name=comp_map.get(t.crawler_company_id),
                company_ids=mapping_ids.get(t.crawler_company_id, []),
                status=t.status,
                used_ats=t.used_ats,
                used_ai_search=t.used_ai_search,
                jobs_discovered=t.jobs_discovered,
                jobs_imported=t.jobs_imported,
                jobs_updated=t.jobs_updated,
                jobs_skipped_dup=t.jobs_skipped_dup,
                jobs_filtered_out=t.jobs_filtered_out,
                jobs_closed=t.jobs_closed,
                error_message=t.error_message,
                started_at=t.started_at,
                finished_at=t.finished_at,
            )
            for t in tasks
        ]

    return CrawlBatchResponse(
        id=batch.id,
        trigger_type=batch.trigger_type,
        mode=batch.mode,
        status=batch.status,
        companies_total=batch.companies_total,
        companies_done=batch.companies_done,
        companies_failed=batch.companies_failed,
        ats_hits=batch.ats_hits,
        ai_search_calls=batch.ai_search_calls,
        jobs_discovered=batch.jobs_discovered,
        jobs_imported=batch.jobs_imported,
        jobs_updated=batch.jobs_updated,
        jobs_skipped_dup=batch.jobs_skipped_dup,
        jobs_filtered_out=batch.jobs_filtered_out,
        jobs_closed=batch.jobs_closed,
        error_message=batch.error_message,
        started_at=batch.started_at,
        finished_at=batch.finished_at,
        created_at=batch.created_at,
        tasks=task_responses,
    )
