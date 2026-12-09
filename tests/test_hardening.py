import json
from datetime import timedelta

import httpx
from sqlalchemy import select

from app.crawlers.ats_client import DirectAtsClient, detect_ats_from_text
from app.crawlers.openai_web_search import OpenAiWebSearchProvider
from app.crawlers.safe_fetcher import SafeHttpFetcher
from app.models import CrawlBatch, CrawlerCompany, CrawlerCompanyMapping, CrawlTask, utc_now
from app.schemas import CompanySyncItem, CrawlTriggerRequest
from app.services.company_service import sync_companies
from app.services.crawl_orchestrator import (
    InMemoryAiBudgetTracker,
    create_crawl_batch,
    execute_crawl_batch,
    recover_stale_running_batches,
)
from app.services.filter_service import is_tech_role

HEADERS = {"X-API-Key": "test-secret-key"}


def test_filter_rejects_chief_of_staff_and_keeps_staff_engineer():
    assert is_tech_role("Chief of Staff") is False
    assert is_tech_role("Principal Consultant") is False
    assert is_tech_role("Staff Software Engineer") is True
    assert is_tech_role("Principal Cloud Architect") is True


async def test_recruitee_and_pinpoint_ats_connectors(test_settings):
    rc = detect_ats_from_text("https://acme-tech.recruitee.com/o/backend")
    assert rc is not None and rc.provider == "RECRUITEE" and rc.slug == "acme-tech"

    pp = detect_ats_from_text("https://nova-ai.pinpointhq.com/en/postings/123")
    assert pp is not None and pp.provider == "PINPOINT" and pp.slug == "nova-ai"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://acme-tech.recruitee.com/api/offers/":
            return httpx.Response(
                200,
                json={
                    "offers": [
                        {
                            "id": 42,
                            "status": "published",
                            "title": "Senior DevOps Engineer",
                            "careers_url": "https://acme-tech.recruitee.com/o/senior-devops",
                            "location": "Remote Europe",
                            "remote": True,
                            "description": "<p>Manage Kubernetes, Terraform, and AWS production pipelines.</p>" * 4,
                            "requirements": "<p>5+ years DevOps and CI/CD.</p>",
                            "published_at": "2026-12-01T00:00:00Z",
                        },
                        {
                            "id": 43,
                            "status": "closed",
                            "title": "Closed Role",
                            "careers_url": "https://acme-tech.recruitee.com/o/closed",
                            "remote": True,
                        },
                    ]
                },
            )
        if url == "https://nova-ai.pinpointhq.com/postings.json":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "pp-99",
                            "title": "Staff ML Engineer",
                            "url": "https://nova-ai.pinpointhq.com/postings/pp-99",
                            "workplace_type": "hybrid",
                            "location": {"name": "Singapore"},
                            "description": "<p>Build LLM training and evaluation infrastructure at scale.</p>" * 4,
                            "created_at": "2026-12-02T00:00:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with SafeHttpFetcher(test_settings, transport=httpx.MockTransport(handler), validate_dns=False) as fetcher:
        client = DirectAtsClient(fetcher)
        rc_jobs = await client.fetch_jobs("RECRUITEE", "acme-tech", "acme.io")
        assert len(rc_jobs) == 1
        assert rc_jobs[0].jd_source == "Recruitee"
        assert rc_jobs[0].work_type == "Remote"
        assert rc_jobs[0].jd_completeness == "FULL"

        pp_jobs = await client.fetch_jobs("PINPOINT", "nova-ai", "nova.ai")
        assert len(pp_jobs) == 1
        assert pp_jobs[0].jd_source == "Pinpoint"
        assert pp_jobs[0].work_type == "Hybrid"
        assert pp_jobs[0].jd_completeness == "FULL"


async def test_llm_retries_429_and_does_not_waste_budget_when_no_pages(db_session, test_settings):
    vcodex_settings = test_settings.model_copy(
        update={
            "openai_base_url": "https://api.vcodex.ai/v1",
            "openai_model": "qwen/deepseek-v4.1-flash",
            "ai_api_mode": "auto",
            "llm_max_retries": 2,
        }
    )

    # Part 1: Company with 404 everywhere -> budget MUST NOT be consumed!
    empty_fetcher = SafeHttpFetcher(
        vcodex_settings,
        transport=httpx.MockTransport(lambda req: httpx.Response(404)),
        validate_dns=False,
    )
    budget = InMemoryAiBudgetTracker(initial_used=0)
    await sync_companies(
        db_session,
        [CompanySyncItem(company_id="lead-empty", company_name="Ghost Corp", website="https://ghostcorp.example")],
    )
    batch = await create_crawl_batch(
        db_session,
        CrawlTriggerRequest(company_ids=["lead-empty"], mode="ALL_PLATFORMS", force=True),
        vcodex_settings,
    )
    await execute_crawl_batch(
        db_session,
        batch.id,
        settings=vcodex_settings,
        ats_client=DirectAtsClient(empty_fetcher),
        openai_provider=OpenAiWebSearchProvider(vcodex_settings, fetcher=empty_fetcher),
        budget_tracker=budget,
    )
    assert budget.used == 0

    # Part 2: Transient 429 with Retry-After -> retries and succeeds cleanly!
    attempts = 0

    def site_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://retryco.ai/careers":
            return httpx.Response(
                200,
                text="<html><body><main><h1>Careers at RetryCo</h1>"
                "<p>We are hiring a Remote Senior Backend Engineer (Python, FastAPI, PostgreSQL, AWS) full-time.</p>" * 3
                + "</main></body></html>",
            )
        return httpx.Response(404)

    def llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "rate_limited"})
        return httpx.Response(
            201,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "jobs": [
                                        {
                                            "job_title": "Senior Backend Engineer",
                                            "job_url": "https://retryco.ai/careers",
                                            "location": "Remote",
                                            "work_type": "Remote",
                                            "jd_source": "Company Careers",
                                            "posted_date": None,
                                            "job_description": "Build Python FastAPI and PostgreSQL services remotely at RetryCo." * 4,
                                            "jd_completeness": "FULL",
                                            "company_match_confidence": "HIGH",
                                            "match_evidence": "retryco.ai/careers",
                                        }
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    site_fetcher = SafeHttpFetcher(
        vcodex_settings, transport=httpx.MockTransport(site_handler), validate_dns=False
    )
    provider = OpenAiWebSearchProvider(
        vcodex_settings, fetcher=site_fetcher, transport=httpx.MockTransport(llm_handler)
    )
    jobs = await provider.discover_jobs(
        company_name="RetryCo",
        canonical_domain="retryco.ai",
        website="https://retryco.ai",
        linkedin_url=None,
        linkedin_slug=None,
        consume_budget=lambda: budget.try_consume(10),
    )
    assert attempts == 2
    assert budget.used == 1
    assert len(jobs) == 1
    assert jobs[0].job_title == "Senior Backend Engineer"


async def test_delete_company_promotes_primary_then_cascades(api_client, db_session):
    await api_client.post(
        "/api/v1/companies/sync",
        headers=HEADERS,
        json={
            "companies": [
                {"company_id": "del-1", "company_name": "Acme Inc", "website": "https://acme-del.io"},
                {"company_id": "del-2", "company_name": "Acme Alias", "website": "https://acme-del.io"},
            ]
        },
    )

    # Delete primary -> alias gets promoted to primary, company kept
    r1 = await api_client.delete("/api/v1/companies/del-1", headers=HEADERS)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["company_deleted"] is False
    assert d1["remaining_mappings"] == 1
    alias = await db_session.get(CrawlerCompanyMapping, "del-2")
    assert alias is not None and alias.is_primary is True

    # Delete last mapping -> canonical CrawlerCompany deleted
    r2 = await api_client.delete("/api/v1/companies/del-2", headers=HEADERS)
    assert r2.status_code == 200
    assert r2.json()["company_deleted"] is True
    assert r2.json()["remaining_mappings"] == 0
    remaining_companies = list((await db_session.execute(select(CrawlerCompany))).scalars().all())
    assert remaining_companies == []

    # Deleting nonexistent returns 404
    r3 = await api_client.delete("/api/v1/companies/del-2", headers=HEADERS)
    assert r3.status_code == 404


async def test_recover_stale_running_batches(db_session):
    comp = CrawlerCompany(company_name="Stuck Co", normalized_name="stuck")
    db_session.add(comp)
    await db_session.flush()

    old_ts = utc_now() - timedelta(minutes=90)
    stale_batch = CrawlBatch(
        trigger_type="SCHEDULED",
        mode="ATS_FIRST",
        status="RUNNING",
        companies_total=1,
        started_at=old_ts,
        updated_at=old_ts,
    )
    fresh_batch = CrawlBatch(
        trigger_type="API_MANUAL",
        mode="ATS_FIRST",
        status="RUNNING",
        companies_total=1,
        started_at=utc_now(),
        updated_at=utc_now(),
    )
    db_session.add_all([stale_batch, fresh_batch])
    await db_session.flush()

    stale_task = CrawlTask(batch_id=stale_batch.id, crawler_company_id=comp.id, status="RUNNING")
    fresh_task = CrawlTask(batch_id=fresh_batch.id, crawler_company_id=comp.id, status="RUNNING")
    db_session.add_all([stale_task, fresh_task])
    await db_session.commit()

    recovered = await recover_stale_running_batches(db_session, max_age_minutes=60)
    assert recovered == 1

    await db_session.refresh(stale_batch)
    await db_session.refresh(stale_task)
    await db_session.refresh(fresh_batch)
    assert stale_batch.status == "FAILED"
    assert stale_batch.companies_failed == 1
    assert stale_task.status == "FAILED"
    assert fresh_batch.status == "RUNNING"
