from datetime import date, timedelta

from sqlalchemy import select

from app.crawlers.types import RawJobCandidate
from app.models import CrawledJob, CrawlerCompany
from app.services.filter_service import evaluate_job_candidate
from app.services.job_dedup_service import upsert_company_jobs


def test_filter_enforces_tech_and_remote_hybrid(test_settings):
    today = date.today()
    good_remote = RawJobCandidate(
        job_title="Senior Backend Engineer",
        job_url="https://boards.greenhouse.io/acme/jobs/1",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description="Build Java Spring Boot microservices and scalable APIs." * 6,
        location="Remote",
        work_type="Remote",
        posted_date=today - timedelta(days=2),
        jd_completeness="FULL",
        company_match_confidence="HIGH",
    )
    res_good = evaluate_job_candidate(good_remote, test_settings, today=today)
    assert res_good.accepted is True
    assert res_good.work_type == "Remote"
    # Marketing controls featured manually unless auto_feature_remote_tech=True
    assert res_good.featured is False

    featured_settings = test_settings.model_copy(update={"auto_feature_remote_tech": True})
    assert evaluate_job_candidate(good_remote, featured_settings, today=today).featured is True

    onsite_tech = RawJobCandidate(
        job_title="Senior Backend Engineer",
        job_url="https://boards.greenhouse.io/acme/jobs/2",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description="On-site only in NYC office.",
        location="New York, NY",
        work_type="Onsite",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
    )
    res_onsite = evaluate_job_candidate(onsite_tech, test_settings, today=today)
    assert res_onsite.accepted is False
    assert res_onsite.reason == "DISALLOWED_WORK_TYPE:Onsite"

    non_tech = RawJobCandidate(
        job_title="Account Executive",
        job_url="https://boards.greenhouse.io/acme/jobs/3",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description="Drive enterprise SaaS quota.",
        location="Remote",
        work_type="Remote",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
    )
    res_sales = evaluate_job_candidate(non_tech, test_settings, today=today)
    assert res_sales.accepted is False
    assert res_sales.reason == "NON_TECH_ROLE"

    for non_tech_title in (
        "Senior Contracts Manager",
        "Procurement Lead",
        "Director of Technology Partnerships",
    ):
        cand = RawJobCandidate(
            job_title=non_tech_title,
            job_url="https://boards.greenhouse.io/acme/jobs/99",
            jd_source="Greenhouse",
            crawl_method="ATS_API",
            job_description="Work closely with software engineering, cloud infrastructure, and AI developer teams.",
            location="Remote",
            work_type="Remote",
            jd_completeness="FULL",
            company_match_confidence="HIGH",
        )
        assert evaluate_job_candidate(cand, test_settings, today=today).reason == "NON_TECH_ROLE"

    stale = RawJobCandidate(
        job_title="Staff ML Engineer",
        job_url="https://boards.greenhouse.io/acme/jobs/4",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description="Train LLM models remotely." * 5,
        location="Remote",
        work_type="Remote",
        posted_date=today - timedelta(days=60),
        jd_completeness="FULL",
        company_match_confidence="HIGH",
    )
    assert evaluate_job_candidate(stale, test_settings, today=today).reason == "STALE_POSTED_DATE"


async def test_cross_platform_dedup_upgrades_snippet_to_ats_and_auto_closes(db_session, test_settings):
    comp = CrawlerCompany(
        company_name="Acme AI",
        normalized_name="acme ai",
        canonical_domain="acme.ai",
    )
    db_session.add(comp)
    await db_session.flush()

    # Crawl 1: LinkedIn snippet comes in first
    linkedin_cand = RawJobCandidate(
        job_title="Senior Backend Engineer (Remote)",
        job_url="https://www.linkedin.com/jobs/view/999888",
        jd_source="LinkedIn (Snippet)",
        crawl_method="AI_WEB_SEARCH",
        job_description="Acme AI is hiring a Senior Backend Engineer working with Python and Postgres.",
        location="Remote",
        work_type="Remote",
        jd_completeness="SNIPPET",
        company_match_confidence="HIGH",
        source_prefix="li",
    )
    dec1 = evaluate_job_candidate(linkedin_cand, test_settings)
    stats1 = await upsert_company_jobs(db_session, comp, [(linkedin_cand, dec1)], test_settings, close_missing=True)
    assert stats1.imported == 1

    saved_job = (await db_session.execute(select(CrawledJob))).scalar_one()
    original_job_id = saved_job.job_id
    assert saved_job.jd_completeness == "SNIPPET"
    assert saved_job.featured is False

    # Crawl 2: Same role discovered on Greenhouse with FULL JD -> must keep same job_id & upgrade content
    gh_cand = RawJobCandidate(
        job_title="Senior Backend Engineer",
        job_url="https://boards.greenhouse.io/acmeai/jobs/42",
        jd_source="Greenhouse",
        crawl_method="ATS_API",
        job_description="Full official JD: Design and scale Python, FastAPI, PostgreSQL, Redis, and AWS microservices. " * 6,
        location="Singapore, Remote",
        work_type="Remote",
        external_native_id="gh:acmeai:42",
        jd_completeness="FULL",
        company_match_confidence="HIGH",
        source_prefix="gh",
    )
    dec2 = evaluate_job_candidate(gh_cand, test_settings.model_copy(update={"auto_feature_remote_tech": True}))
    stats2 = await upsert_company_jobs(db_session, comp, [(gh_cand, dec2)], test_settings, close_missing=True)
    assert stats2.imported == 0
    assert stats2.updated == 1

    all_rows = list((await db_session.execute(select(CrawledJob))).scalars().all())
    assert len(all_rows) == 1
    assert all_rows[0].job_id == original_job_id
    assert all_rows[0].jd_source == "Greenhouse"
    assert all_rows[0].jd_completeness == "FULL"
    assert all_rows[0].featured is True

    # Crawl 3 & 4: Job disappears across 2 consecutive successful crawls -> auto-closes
    stats3 = await upsert_company_jobs(db_session, comp, [], test_settings, close_missing=True)
    assert stats3.closed == 0
    stats4 = await upsert_company_jobs(db_session, comp, [], test_settings, close_missing=True)
    assert stats4.closed == 1
    assert all_rows[0].job_status == "CLOSED"
