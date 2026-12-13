import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Protocol

from redis.asyncio import Redis
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.crawlers.ats_client import DirectAtsClient
from app.crawlers.openai_web_search import AiBudgetExhaustedError, OpenAiWebSearchProvider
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
    """Atomic daily counter in Redis protecting AI search/extraction spend (resets at local midnight)."""

    def __init__(self, redis_url: str, tz: tzinfo | None = None) -> None:
        self.redis_url = redis_url
        self.tz = tz or UTC

    def _today_key(self) -> str:
        return f"txcrawler:ai_search_calls:{datetime.now(self.tz).date().isoformat()}"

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


@dataclass(slots=True)
class _CompanySnapshot:
    id: str
    company_name: str
    canonical_domain: str | None
    website: str | None
    linkedin_url: str | None
    linkedin_slug: str | None
    ats_provider: str | None
    ats_slug: str | None
    ats_checked_at: datetime | None


@dataclass(slots=True)
class _CompanyCrawlOutcome:
    used_ats: bool = False
    used_ai_search: bool = False
    source_succeeded: bool = False
    can_close_missing: bool = False
    skipped_budget: bool = False
    discovered_count: int = 0
    filtered_out: int = 0
    accepted: list[tuple[RawJobCandidate, FilterDecision]] = field(default_factory=list)
    ats_updated: bool = False
    ats_provider: str | None = None
    ats_slug: str | None = None
    ats_checked_at: datetime | None = None


async def execute_crawl_batch(
    session: AsyncSession,
    batch_id: str,
    settings: Settings | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    ats_client: DirectAtsClient | None = None,
    openai_provider: OpenAiWebSearchProvider | None = None,
    budget_tracker: AiBudgetTracker | None = None,
) -> CrawlBatch | None:
    """Execute all QUEUED CrawlTasks inside a CrawlBatch (concurrently when session_factory is provided)."""
    cfg = settings or get_settings()
    batch = await session.get(CrawlBatch, batch_id)
    if batch is None:
        logger.warning("CrawlBatch %s not found", batch_id)
        return None
    if batch.status in {"COMPLETED", "PARTIAL", "FAILED"}:
        return batch

    owns_fetcher = ats_client is None and openai_provider is None
    fetcher = SafeHttpFetcher(cfg)
    if owns_fetcher:
        await fetcher.__aenter__()
    ats = ats_client or DirectAtsClient(fetcher)
    ai = openai_provider or OpenAiWebSearchProvider(cfg, fetcher=fetcher)
    budget = budget_tracker or RedisAiBudgetTracker(cfg.redis_url, tz=cfg.schedule_tzinfo())

    batch.status = "RUNNING"
    batch.started_at = utc_now()
    await session.commit()

    try:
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

        concurrency = max(1, cfg.crawl_concurrency)
        if concurrency > 1 and session_factory is not None and len(tasks) > 1:
            task_ids = [t.id for t in tasks]
            batch_mode = batch.mode
            semaphore = asyncio.Semaphore(concurrency)
            logger.info(
                "Executing CrawlBatch %s (%d companies) with concurrency=%d",
                batch.id,
                len(task_ids),
                concurrency,
            )

            async def _bounded_run(tid: str) -> None:
                async with semaphore:
                    await _execute_task_isolated(
                        session_factory,
                        batch.id,
                        batch_mode,
                        tid,
                        cfg,
                        ats,
                        ai,
                        budget,
                    )

            await asyncio.gather(*(_bounded_run(tid) for tid in task_ids))
            await session.refresh(batch)
        else:
            for task in tasks:
                await _execute_single_task(session, batch, task, cfg, ats, ai, budget)
    finally:
        if owns_fetcher:
            await fetcher.aclose()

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


async def _run_company_network_crawl(
    snap: _CompanySnapshot,
    batch_mode: str,
    settings: Settings,
    ats: DirectAtsClient,
    ai: OpenAiWebSearchProvider,
    budget: AiBudgetTracker,
) -> _CompanyCrawlOutcome:
    """Execute pure network/AI discovery and filtering without holding any DB session open."""
    outcome = _CompanyCrawlOutcome()
    discovered: list[RawJobCandidate] = []

    # ---- Layer 1: Direct ATS ($0) ----
    ats_provider, ats_slug, ats_updated, ats_checked_at = await _resolve_or_detect_ats_snapshot(
        snap, ats
    )
    if ats_updated:
        outcome.ats_updated = True
        outcome.ats_provider = ats_provider or "NONE"
        outcome.ats_slug = ats_slug
        outcome.ats_checked_at = ats_checked_at

    if ats_provider and ats_slug and ats_provider != "NONE":
        try:
            ats_jobs = await ats.fetch_jobs(ats_provider, ats_slug, snap.canonical_domain)
            discovered.extend(ats_jobs)
            outcome.used_ats = True
            outcome.source_succeeded = True
            outcome.can_close_missing = True
        except Exception as exc:
            logger.warning(
                "Direct ATS fetch failed for %s (%s/%s): %s",
                snap.company_name,
                ats_provider,
                ats_slug,
                exc,
            )

    # ---- Layer 2: AI Web Discovery / Search (budget consumed ONLY when an LLM request is actually sent) ----
    should_run_ai = batch_mode == "ALL_PLATFORMS" or not discovered
    if should_run_ai and ai.is_configured:
        llm_budget_consumed = False

        async def _consume_llm_budget() -> bool:
            nonlocal llm_budget_consumed
            ok = await budget.try_consume(settings.daily_ai_search_cap)
            if ok:
                llm_budget_consumed = True
            return ok

        try:
            ai_jobs = await ai.discover_jobs(
                company_name=snap.company_name,
                canonical_domain=snap.canonical_domain,
                website=snap.website,
                linkedin_url=snap.linkedin_url,
                linkedin_slug=snap.linkedin_slug,
                max_jobs=settings.max_jobs_per_company,
                consume_budget=_consume_llm_budget,
            )
            discovered.extend(ai_jobs)
            if llm_budget_consumed:
                outcome.used_ai_search = True
            outcome.source_succeeded = True
            # Guard Layer 2 auto-close: only count missing jobs when Layer 2 returned a non-empty
            # parsed listing (prevents a transient fetch/LLM outage from closing all open jobs).
            if len(ai_jobs) > 0:
                outcome.can_close_missing = True

            # Bonus synergy: if Layer 1 static ATS detection missed an ATS board hidden behind a
            # JS/SPA career page or search result, pull the authoritative ATS JSON API immediately!
            detected_from_l2 = getattr(ai, "last_detected_ats", None)
            if not outcome.used_ats and detected_from_l2:
                l2_provider, l2_slug = detected_from_l2
                try:
                    l2_ats_jobs = await ats.fetch_jobs(l2_provider, l2_slug, snap.canonical_domain)
                    if l2_ats_jobs:
                        discovered.extend(l2_ats_jobs)
                        outcome.used_ats = True
                        outcome.source_succeeded = True
                        outcome.can_close_missing = True
                        outcome.ats_updated = True
                        outcome.ats_provider = l2_provider
                        outcome.ats_slug = l2_slug
                        outcome.ats_checked_at = utc_now()
                        logger.info(
                            "Layer 2 unlocked hidden %s/%s ATS board for %s (%d jobs)",
                            l2_provider,
                            l2_slug,
                            snap.company_name,
                            len(l2_ats_jobs),
                        )
                except Exception as exc:
                    logger.debug(
                        "Layer 2 secondary ATS fetch failed for %s (%s/%s): %s",
                        snap.company_name,
                        l2_provider,
                        l2_slug,
                        exc,
                    )
        except AiBudgetExhaustedError:
            if not discovered:
                outcome.skipped_budget = True
                return outcome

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

    outcome.discovered_count = len(discovered)
    outcome.filtered_out = filtered_out
    outcome.accepted = accepted
    return outcome


async def _execute_task_isolated(
    session_factory: async_sessionmaker[AsyncSession],
    batch_id: str,
    batch_mode: str,
    task_id: str,
    settings: Settings,
    ats: DirectAtsClient,
    ai: OpenAiWebSearchProvider,
    budget: AiBudgetTracker,
) -> None:
    """Run one CrawlTask with isolated short DB sessions and atomic CrawlBatch counter increments."""
    # Phase A: short read session — mark RUNNING and snapshot company attributes
    async with session_factory() as read_session:
        task = await read_session.get(CrawlTask, task_id)
        if task is None:
            return
        company = await read_session.get(CrawlerCompany, task.crawler_company_id)
        now = utc_now()
        if company is None:
            task.status = "FAILED"
            task.error_message = "CrawlerCompany record no longer exists"
            task.finished_at = now
            await read_session.execute(
                update(CrawlBatch)
                .where(CrawlBatch.id == batch_id)
                .values(
                    companies_done=CrawlBatch.companies_done + 1,
                    companies_failed=CrawlBatch.companies_failed + 1,
                    updated_at=now,
                )
            )
            await read_session.commit()
            return

        task.status = "RUNNING"
        task.started_at = now
        snap = _CompanySnapshot(
            id=company.id,
            company_name=company.company_name,
            canonical_domain=company.canonical_domain,
            website=company.website,
            linkedin_url=company.linkedin_url,
            linkedin_slug=company.linkedin_slug,
            ats_provider=company.ats_provider,
            ats_slug=company.ats_slug,
            ats_checked_at=company.ats_checked_at,
        )
        await read_session.commit()

    # Phase B: pure network / AI crawling (bounded by per_company_timeout_seconds, no DB lock held)
    try:
        outcome = await asyncio.wait_for(
            _run_company_network_crawl(snap, batch_mode, settings, ats, ai, budget),
            timeout=settings.per_company_timeout_seconds,
        )
    except TimeoutError:
        msg = f"Company crawl timed out after {settings.per_company_timeout_seconds}s"
        logger.warning("%s for %s", msg, snap.company_name)
        await _persist_task_failure(session_factory, batch_id, task_id, snap.id, msg)
        return
    except Exception as exc:
        logger.exception("Crawl task failed for company %s: %s", snap.company_name, exc)
        await _persist_task_failure(session_factory, batch_id, task_id, snap.id, str(exc))
        return

    # Phase C: short write session — persist jobs, task result, and atomic batch increments
    try:
        async with session_factory() as write_session:
            task = await write_session.get(CrawlTask, task_id)
            company = await write_session.get(CrawlerCompany, snap.id)
            if task is None or company is None:
                return

            now = utc_now()
            if outcome.ats_updated:
                company.ats_provider = outcome.ats_provider
                company.ats_slug = outcome.ats_slug
                company.ats_checked_at = outcome.ats_checked_at

            if outcome.skipped_budget:
                err_msg = f"Daily AI search cap ({settings.daily_ai_search_cap}) reached"
                task.status = "SKIPPED_BUDGET"
                task.error_message = err_msg
                task.finished_at = now
                company.last_crawl_status = "SKIPPED_BUDGET"
                company.last_crawl_error = err_msg
                company.updated_at = now
                await write_session.execute(
                    update(CrawlBatch)
                    .where(CrawlBatch.id == batch_id)
                    .values(
                        companies_done=CrawlBatch.companies_done + 1,
                        companies_failed=CrawlBatch.companies_failed + 1,
                        updated_at=now,
                    )
                )
                await write_session.commit()
                return

            stats = await upsert_company_jobs(
                write_session,
                company,
                outcome.accepted,
                settings,
                close_missing=outcome.can_close_missing,
            )

            task.status = "COMPLETED"
            task.used_ats = outcome.used_ats
            task.used_ai_search = outcome.used_ai_search
            task.jobs_discovered = outcome.discovered_count
            task.jobs_imported = stats.imported
            task.jobs_updated = stats.updated
            task.jobs_skipped_dup = stats.skipped_dup
            task.jobs_filtered_out = outcome.filtered_out
            task.jobs_closed = stats.closed
            task.finished_at = now

            company.last_crawled_at = now
            company.last_crawl_status = "COMPLETED"
            company.last_crawl_error = None
            company.updated_at = now

            await write_session.execute(
                update(CrawlBatch)
                .where(CrawlBatch.id == batch_id)
                .values(
                    companies_done=CrawlBatch.companies_done + 1,
                    ats_hits=CrawlBatch.ats_hits + (1 if outcome.used_ats else 0),
                    ai_search_calls=CrawlBatch.ai_search_calls + (1 if outcome.used_ai_search else 0),
                    jobs_discovered=CrawlBatch.jobs_discovered + outcome.discovered_count,
                    jobs_imported=CrawlBatch.jobs_imported + stats.imported,
                    jobs_updated=CrawlBatch.jobs_updated + stats.updated,
                    jobs_skipped_dup=CrawlBatch.jobs_skipped_dup + stats.skipped_dup,
                    jobs_filtered_out=CrawlBatch.jobs_filtered_out + outcome.filtered_out,
                    jobs_closed=CrawlBatch.jobs_closed + stats.closed,
                    updated_at=now,
                )
            )
            await write_session.commit()
    except Exception as exc:
        logger.exception("Failed persisting crawl result for %s: %s", snap.company_name, exc)
        await _persist_task_failure(session_factory, batch_id, task_id, snap.id, str(exc))


async def _persist_task_failure(
    session_factory: async_sessionmaker[AsyncSession],
    batch_id: str,
    task_id: str,
    company_id: str,
    error_text: str,
) -> None:
    async with session_factory() as fail_session:
        now = utc_now()
        err = error_text[:2000]
        task = await fail_session.get(CrawlTask, task_id)
        if task is not None:
            task.status = "FAILED"
            task.error_message = err
            task.finished_at = now
        company = await fail_session.get(CrawlerCompany, company_id)
        if company is not None:
            company.last_crawled_at = now
            company.last_crawl_status = "FAILED"
            company.last_crawl_error = err
            company.updated_at = now
        await fail_session.execute(
            update(CrawlBatch)
            .where(CrawlBatch.id == batch_id)
            .values(
                companies_done=CrawlBatch.companies_done + 1,
                companies_failed=CrawlBatch.companies_failed + 1,
                updated_at=now,
            )
        )
        await fail_session.commit()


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

    snap = _CompanySnapshot(
        id=company.id,
        company_name=company.company_name,
        canonical_domain=company.canonical_domain,
        website=company.website,
        linkedin_url=company.linkedin_url,
        linkedin_slug=company.linkedin_slug,
        ats_provider=company.ats_provider,
        ats_slug=company.ats_slug,
        ats_checked_at=company.ats_checked_at,
    )

    try:
        outcome = await asyncio.wait_for(
            _run_company_network_crawl(snap, batch.mode, settings, ats, ai, budget),
            timeout=settings.per_company_timeout_seconds,
        )

        if outcome.ats_updated:
            company.ats_provider = outcome.ats_provider
            company.ats_slug = outcome.ats_slug
            company.ats_checked_at = outcome.ats_checked_at

        if outcome.skipped_budget:
            task.status = "SKIPPED_BUDGET"
            task.error_message = f"Daily AI search cap ({settings.daily_ai_search_cap}) reached"
            task.finished_at = utc_now()
            company.last_crawl_status = "SKIPPED_BUDGET"
            company.last_crawl_error = task.error_message
            batch.companies_done += 1
            batch.companies_failed += 1
            await session.commit()
            return

        stats = await upsert_company_jobs(
            session,
            company,
            outcome.accepted,
            settings,
            close_missing=outcome.can_close_missing,
        )

        now = utc_now()
        task.status = "COMPLETED"
        task.used_ats = outcome.used_ats
        task.used_ai_search = outcome.used_ai_search
        task.jobs_discovered = outcome.discovered_count
        task.jobs_imported = stats.imported
        task.jobs_updated = stats.updated
        task.jobs_skipped_dup = stats.skipped_dup
        task.jobs_filtered_out = outcome.filtered_out
        task.jobs_closed = stats.closed
        task.finished_at = now

        company.last_crawled_at = now
        company.last_crawl_status = "COMPLETED"
        company.last_crawl_error = None
        company.updated_at = now

        batch.companies_done += 1
        if outcome.used_ats:
            batch.ats_hits += 1
        if outcome.used_ai_search:
            batch.ai_search_calls += 1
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


async def _resolve_or_detect_ats_snapshot(
    snap: _CompanySnapshot, ats: DirectAtsClient
) -> tuple[str | None, str | None, bool, datetime | None]:
    now = utc_now()
    if snap.ats_provider and snap.ats_provider != "NONE" and snap.ats_slug:
        return snap.ats_provider, snap.ats_slug, False, None

    # Skip re-probing NONE within ATS_RECHECK_DAYS
    if snap.ats_provider == "NONE" and snap.ats_checked_at is not None:
        checked = snap.ats_checked_at
        if checked.tzinfo is None:
            checked = checked.replace(tzinfo=UTC)
        if now - checked < timedelta(days=ATS_RECHECK_DAYS):
            return None, None, False, None

    if not snap.canonical_domain and not snap.website:
        return None, None, False, None

    detected = await ats.detect_ats(snap.canonical_domain, website=snap.website)
    if detected is not None:
        return detected.provider, detected.slug, True, now

    return None, None, True, now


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


async def recover_stale_running_batches(
    session: AsyncSession, *, max_age_minutes: int = 60
) -> int:
    """
    Recover any CrawlBatches stuck in RUNNING beyond max_age_minutes (e.g. after a worker crash
    or container restart) by marking remaining RUNNING/QUEUED tasks FAILED and finalizing the batch.
    """
    now = utc_now()
    cutoff = now - timedelta(minutes=max(1, max_age_minutes))
    stale_batches = list(
        (
            await session.execute(
                select(CrawlBatch).where(
                    CrawlBatch.status == "RUNNING",
                    CrawlBatch.updated_at < cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    if not stale_batches:
        return 0

    for batch in stale_batches:
        stuck_tasks = list(
            (
                await session.execute(
                    select(CrawlTask).where(
                        CrawlTask.batch_id == batch.id,
                        CrawlTask.status.in_(["QUEUED", "RUNNING"]),
                    )
                )
            )
            .scalars()
            .all()
        )
        for task in stuck_tasks:
            task.status = "FAILED"
            task.error_message = "Recovered after worker restart/timeout"
            task.finished_at = now
            batch.companies_done += 1
            batch.companies_failed += 1

        batch.status = "FAILED" if batch.companies_failed >= max(1, batch.companies_total) else "PARTIAL"
        batch.error_message = "Recovered after worker restart/timeout"
        batch.finished_at = now
        batch.updated_at = now

    await session.commit()
    return len(stale_batches)
