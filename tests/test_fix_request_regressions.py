from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.crawlers.types import RawJobCandidate
from app.models import CrawledJob, CrawlerCompany, CrawlerCompanyMapping
from app.schemas import CrawlTriggerRequest
from app.services.crawl_orchestrator import (
    InMemoryAiBudgetTracker,
    create_crawl_batch,
    execute_crawl_batch,
)
from app.services.filter_service import evaluate_job_candidate
from app.services.job_dedup_service import close_stale_unseen_jobs, upsert_company_jobs

API_HEADERS = {"X-API-Key": "test-secret-key"}


class _NoAtsStub:
    async def detect_ats(self, domain, website=None):
        return None

    async def fetch_jobs(self, provider, slug, domain):
        return []


class _SequenceLayer2Stub:
    is_configured = True

    def __init__(self, runs: list[list[RawJobCandidate]]) -> None:
        self.runs = runs
        self.idx = 0

    async def discover_jobs(self, **kwargs):
        jobs = self.runs[min(self.idx, len(self.runs) - 1)]
        self.idx += 1
        return list(jobs)


def _make_ats_job(idx: int, *, title: str | None = None, location: str = "Remote (US)") -> RawJobCandidate:
    return RawJobCandidate(
        job_title=title or f"Senior Backend Engineer {idx}",
        job_url=f"https://boards.greenhouse.io/acme/jobs/{idx}",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description=f"Build distributed Python and PostgreSQL services for team {idx}. " * 6,
        location=location,
        work_type="Remote",
        external_native_id=f"gh:acme:{idx}",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
        source_prefix="gh",
    )


def _make_career_job(idx: int) -> RawJobCandidate:
    return RawJobCandidate(
        job_title=f"Staff Platform Engineer {idx}",
        job_url=f"https://acme.io/careers/role-{idx}",
        jd_source="Company Careers",
        crawl_method="AI_WEB_SEARCH",
        job_description=f"Own Kubernetes and observability stack for squad {idx}. " * 6,
        location="Remote",
        work_type="Remote",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
        source_prefix="cc",
    )


async def test_fix1_noop_recrawl_does_not_bump_updated_at_and_incremental_pull_returns_zero(
    api_client, db_session, test_settings
):
    """P0 #1: Crawling the identical ATS payload twice must NOT bump updated_at."""
    comp = CrawlerCompany(
        company_name="Acme Corp",
        normalized_name="acme",
        canonical_domain="acme.io",
        ats_provider="GREENHOUSE",
        ats_slug="acme",
    )
    db_session.add(comp)
    await db_session.flush()
    db_session.add(
        CrawlerCompanyMapping(
            company_id="lead-fix1",
            crawler_company_id=comp.id,
            talentx_company_name="Acme Corp",
            is_primary=True,
        )
    )
    await db_session.commit()

    cand = _make_ats_job(101)
    dec = evaluate_job_candidate(cand, test_settings)

    # First crawl imports the job
    s1 = await upsert_company_jobs(db_session, comp, [(cand, dec)], test_settings, close_missing=True)
    await db_session.commit()
    assert s1.imported == 1

    job_after_first = (await db_session.execute(select(CrawledJob))).scalar_one()
    first_updated_at = job_after_first.updated_at
    after_first_crawl = (first_updated_at.replace(tzinfo=UTC) + timedelta(seconds=1)).isoformat()

    # Second crawl sees the exact same payload (modifies last_seen_at / jd_checked / missed_crawl_count)
    s2 = await upsert_company_jobs(db_session, comp, [(cand, dec)], test_settings, close_missing=True)
    await db_session.commit()
    assert s2.imported == 0
    assert s2.updated == 0
    assert s2.skipped_dup == 1

    await db_session.refresh(job_after_first)
    assert job_after_first.updated_at == first_updated_at

    # Incremental pull after first crawl must return 0 items
    resp = await api_client.get(
        "/api/v1/jobs",
        params={"status": "ALL", "updated_since": after_first_crawl},
        headers=API_HEADERS,
    )
    assert resp.status_code == 200
    assert resp.json()["count"] == 0
    assert resp.json()["items"] == []


async def test_fix2_layer2_career_jobs_auto_close_after_misses_and_guard_empty_failure(
    api_client, db_session, test_settings
):
    """P0 #2 (miss count): Career-page company with 3 jobs -> 2nd & 3rd crawls return 2 -> missing job CLOSED."""
    comp = CrawlerCompany(
        company_name="CareerOnly Inc",
        normalized_name="careeronly",
        canonical_domain="careeronly.io",
        ats_provider="NONE",
    )
    db_session.add(comp)
    await db_session.flush()
    db_session.add(
        CrawlerCompanyMapping(
            company_id="lead-fix2",
            crawler_company_id=comp.id,
            talentx_company_name="CareerOnly Inc",
            is_primary=True,
        )
    )
    await db_session.commit()

    j1, j2, j3 = _make_career_job(1), _make_career_job(2), _make_career_job(3)
    # Run 1: 3 jobs; Run 2: [] (transient failure -> MUST NOT close); Run 3: 2 jobs (miss 1); Run 4: 2 jobs (miss 2 -> CLOSED)
    ai_stub = _SequenceLayer2Stub([[j1, j2, j3], [], [j1, j2], [j1, j2]])
    ats_stub = _NoAtsStub()

    async def _run_batch():
        req = CrawlTriggerRequest(company_ids=["lead-fix2"], mode="ALL_PLATFORMS", force=True)
        batch = await create_crawl_batch(db_session, req, test_settings)
        await execute_crawl_batch(
            db_session,
            batch.id,
            settings=test_settings,
            ats_client=ats_stub,
            openai_provider=ai_stub,
            budget_tracker=InMemoryAiBudgetTracker(),
        )
        return batch

    await _run_batch()
    rows = list((await db_session.execute(select(CrawledJob))).scalars().all())
    assert len(rows) == 3
    assert all(r.job_status == "OPEN" for r in rows)
    after_first = (max(r.updated_at for r in rows).replace(tzinfo=UTC) + timedelta(microseconds=1)).isoformat()

    # Run 2 returns [] (simulated transient fetch/LLM empty result): missed_crawl_count must stay 0
    await _run_batch()
    rows = list((await db_session.execute(select(CrawledJob))).scalars().all())
    assert all(r.job_status == "OPEN" and r.missed_crawl_count == 0 for r in rows)

    # Run 3 returns [j1, j2]: j3 miss 1 (still OPEN)
    await _run_batch()
    j3_row = (
        await db_session.execute(select(CrawledJob).where(CrawledJob.job_url == j3.job_url))
    ).scalar_one()
    assert j3_row.job_status == "OPEN"
    assert j3_row.missed_crawl_count == 1

    # Run 4 returns [j1, j2]: j3 miss 2 -> CLOSED and exported in next pull
    await _run_batch()
    await db_session.refresh(j3_row)
    assert j3_row.job_status == "CLOSED"

    pull = await api_client.get(
        "/api/v1/jobs",
        params={"status": "ALL", "updated_since": after_first},
        headers=API_HEADERS,
    )
    assert pull.status_code == 200
    items = pull.json()["items"]
    assert len(items) == 1
    assert items[0]["job_id"] == j3_row.job_id
    assert items[0]["job_status"] == "CLOSED"


async def test_fix2_stale_unseen_14_days_rule_closes_old_jobs(db_session, test_settings):
    """P0 #2 (time rule): OPEN jobs unseen for > stale_job_max_unseen_days are closed with bumped updated_at."""
    comp = CrawlerCompany(company_name="StaleCo", normalized_name="staleco", canonical_domain="staleco.io")
    db_session.add(comp)
    await db_session.flush()

    now = datetime.now(UTC)
    old_seen = now - timedelta(days=15)
    recent_seen = now - timedelta(days=2)

    old_job = CrawledJob(
        job_id="cw-cc-old14d",
        crawler_company_id=comp.id,
        job_title="Senior Engineer",
        normalized_title="senior engineer",
        job_url="https://staleco.io/old",
        canonical_url="https://staleco.io/old",
        work_type="Remote",
        jd_source="Company Careers",
        jd_checked=now.date(),
        featured=False,
        job_description="Full JD",
        crawl_method="AI_WEB_SEARCH",
        content_hash="h1",
        is_tech_role=True,
        company_match_confidence="HIGH",
        job_status="OPEN",
        first_seen_at=old_seen,
        last_seen_at=old_seen,
        updated_at=old_seen,
    )
    recent_job = CrawledJob(
        job_id="cw-cc-recent",
        crawler_company_id=comp.id,
        job_title="Staff Engineer",
        normalized_title="staff engineer",
        job_url="https://staleco.io/recent",
        canonical_url="https://staleco.io/recent",
        work_type="Remote",
        jd_source="Company Careers",
        jd_checked=now.date(),
        featured=False,
        job_description="Full JD",
        crawl_method="AI_WEB_SEARCH",
        content_hash="h2",
        is_tech_role=True,
        company_match_confidence="HIGH",
        job_status="OPEN",
        first_seen_at=recent_seen,
        last_seen_at=recent_seen,
        updated_at=recent_seen,
    )
    db_session.add_all([old_job, recent_job])
    await db_session.commit()

    closed = await close_stale_unseen_jobs(db_session, test_settings, now=now)
    assert closed == 1
    await db_session.refresh(old_job)
    await db_session.refresh(recent_job)
    assert old_job.job_status == "CLOSED"
    assert old_job.updated_at.replace(tzinfo=UTC) == now
    assert recent_job.job_status == "OPEN"


async def test_fix3_max_jobs_per_company_does_not_falsely_close_existing_open_jobs(
    db_session, test_settings
):
    """P0 #3: 10 existing open jobs + crawl returning 20 new jobs first then the 10 existing ones -> all 10 stay OPEN."""
    comp = CrawlerCompany(company_name="BigCo", normalized_name="bigco", canonical_domain="bigco.io")
    db_session.add(comp)
    await db_session.flush()

    existing_10 = [_make_ats_job(i) for i in range(1, 11)]
    existing_pairs = [(c, evaluate_job_candidate(c, test_settings)) for c in existing_10]
    s0 = await upsert_company_jobs(db_session, comp, existing_pairs, test_settings, close_missing=True)
    await db_session.commit()
    assert s0.imported == 10

    # Next two crawls list 20 brand-new postings FIRST, followed by the 10 existing ones
    new_20 = [_make_ats_job(100 + i) for i in range(1, 21)]
    combined = [(c, evaluate_job_candidate(c, test_settings)) for c in (new_20 + existing_10)]

    s1 = await upsert_company_jobs(db_session, comp, combined, test_settings, close_missing=True)
    await db_session.commit()
    assert s1.imported == test_settings.max_jobs_per_company
    assert s1.closed == 0

    s2 = await upsert_company_jobs(db_session, comp, combined, test_settings, close_missing=True)
    await db_session.commit()
    assert s2.closed == 0

    rows = list((await db_session.execute(select(CrawledJob))).scalars().all())
    existing_urls = {c.job_url for c in existing_10}
    existing_rows = [r for r in rows if r.job_url in existing_urls]
    assert len(existing_rows) == 10
    assert all(r.job_status == "OPEN" and r.missed_crawl_count == 0 for r in existing_rows)


async def test_fix4_same_title_different_native_ids_and_locations_stay_separate_and_boilerplate_stripped(
    db_session, test_settings
):
    """P1 #4: Two ATS postings with same title, different native IDs & locations must remain 2 distinct jobs."""
    comp = CrawlerCompany(company_name="GlobalCo", normalized_name="globalco", canonical_domain="globalco.io")
    db_session.add(comp)
    await db_session.flush()

    shared_boilerplate = (
        "GlobalCo is an equal opportunity employer committed to building an inclusive workplace for all.\n"
        "We offer comprehensive healthcare, flexible PTO, home office stipends, and learning budgets globally.\n"
        "Join our mission-driven organization serving enterprise customers across sixty countries worldwide.\n"
    )
    london = RawJobCandidate(
        job_title="Software Engineer",
        job_url="https://boards.greenhouse.io/globalco/jobs/111",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description=shared_boilerplate + "Build UK payments clearing pipelines in Go and Kafka.",
        location="London, UK (Remote)",
        work_type="Remote",
        external_native_id="gh:globalco:111",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
        source_prefix="gh",
    )
    new_york = RawJobCandidate(
        job_title="Software Engineer",
        job_url="https://boards.greenhouse.io/globalco/jobs/222",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description=shared_boilerplate + "Build US billing analytics dashboards in TypeScript and React.",
        location="New York, NY (Remote)",
        work_type="Remote",
        external_native_id="gh:globalco:222",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
        source_prefix="gh",
    )

    pairs = [
        (london, evaluate_job_candidate(london, test_settings)),
        (new_york, evaluate_job_candidate(new_york, test_settings)),
    ]
    stats = await upsert_company_jobs(db_session, comp, pairs, test_settings, close_missing=False)
    await db_session.commit()
    assert stats.imported == 2
    assert stats.skipped_dup == 0

    rows = list((await db_session.execute(select(CrawledJob))).scalars().all())
    assert len(rows) == 2
    assert {r.location for r in rows} == {"London, UK (Remote)", "New York, NY (Remote)"}


async def test_fix6_closed_job_exiting_pull_filters_still_exported_on_status_all(
    api_client, db_session
):
    """P1 #6: A CLOSED job whose work_type/confidence no longer matches OPEN filters is still emitted on status=ALL."""
    comp = CrawlerCompany(company_name="DriftCo", normalized_name="driftco", canonical_domain="driftco.io")
    db_session.add(comp)
    await db_session.flush()
    db_session.add(
        CrawlerCompanyMapping(
            company_id="lead-fix6",
            crawler_company_id=comp.id,
            talentx_company_name="DriftCo",
            is_primary=True,
        )
    )
    now = datetime.now(UTC)
    drifted_closed = CrawledJob(
        job_id="cw-gh-drift1",
        crawler_company_id=comp.id,
        job_title="Backend Engineer",
        normalized_title="backend engineer",
        job_url="https://driftco.io/jobs/1",
        canonical_url="https://driftco.io/jobs/1",
        work_type="Onsite",  # no longer matches Remote/Hybrid!
        jd_source="Greenhouse",
        jd_checked=now.date(),
        featured=False,
        job_description="Full JD",
        crawl_method="ATS_API",
        content_hash="h-drift",
        is_tech_role=True,
        company_match_confidence="LOW",  # dropped below HIGH!
        job_status="CLOSED",
        first_seen_at=now - timedelta(days=5),
        last_seen_at=now - timedelta(days=2),
        updated_at=now,
    )
    db_session.add(drifted_closed)
    await db_session.commit()

    resp = await api_client.get(
        "/api/v1/jobs",
        params={"status": "ALL", "only_tech": "true", "min_confidence": "HIGH"},
        headers=API_HEADERS,
    )
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert len(items) == 1
    assert items[0]["job_id"] == "cw-gh-drift1"
    assert items[0]["job_status"] == "CLOSED"
