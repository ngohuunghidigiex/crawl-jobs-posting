import csv
import io
from datetime import date

import httpx

from app.crawlers.ats_client import DirectAtsClient
from app.crawlers.openai_web_search import OpenAiWebSearchProvider
from app.crawlers.safe_fetcher import SafeHttpFetcher
from app.schemas import CrawlTriggerRequest
from app.services.crawl_orchestrator import (
    InMemoryAiBudgetTracker,
    create_crawl_batch,
    execute_crawl_batch,
)

HEADERS = {"X-API-Key": "test-secret-key"}


async def test_api_key_auth_required(api_client):
    resp = await api_client.get("/api/v1/companies")
    assert resp.status_code == 401

    resp_bad = await api_client.get("/api/v1/companies", headers={"X-API-Key": "wrong"})
    assert resp_bad.status_code == 401


async def test_company_sync_deduplicates_by_domain_and_linkedin(api_client):
    payload = {
        "companies": [
            {
                "company_id": "lead-uuid-1",
                "apollo_account_id": "apollo-acc-1",
                "company_name": "Kite Robotics Pte Ltd",
                "website": "https://www.kiterobotics.com/about",
                "linkedin_url": "https://www.linkedin.com/company/kite-robotics/",
            },
            {
                # Different TalentX lead ID and slightly different name, SAME website domain -> must merge!
                "company_id": "lead-uuid-2",
                "apollo_account_id": "apollo-acc-2",
                "company_name": "Kite Robotics AI",
                "website": "http://kiterobotics.com",
                "linkedin_url": None,
            },
            {
                # Different TalentX lead ID, no website, SAME LinkedIn slug -> must merge!
                "company_id": "lead-uuid-3",
                "company_name": "Kite Robotics Inc.",
                "website": None,
                "linkedin_url": "https://linkedin.com/company/kite-robotics/jobs",
            },
        ]
    }
    resp = await api_client.post("/api/v1/companies/sync", headers=HEADERS, json=payload)
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 3
    assert data["created"] == 1
    assert data["merged_existing"] == 2
    assert len({item["crawler_company_id"] for item in data["items"]}) == 1
    assert data["items"][1]["merged_by"] == "canonical_domain"
    assert data["items"][2]["merged_by"] == "linkedin_slug"


async def test_end_to_end_crawl_pull_and_csv_export(api_client, db_session, test_settings):
    # 1. Sync company (with a duplicate alias pointing to same domain)
    sync_resp = await api_client.post(
        "/api/v1/companies/sync",
        headers=HEADERS,
        json={
            "companies": [
                {
                    "company_id": "lead-kite-primary",
                    "apollo_account_id": "6b0fdd80819ed6000cd5c7a0",
                    "company_name": "Kite Robotics AI",
                    "website": "https://kiterobotics.com",
                    "linkedin_url": "https://www.linkedin.com/company/kiterobotics",
                },
                {
                    "company_id": "lead-kite-dup",
                    "company_name": "Kite Robotics Duplicate",
                    "website": "https://www.kiterobotics.com",
                },
            ]
        },
    )
    assert sync_resp.status_code == 200

    # 2. Run crawl batch with mocked Greenhouse ATS (1 Remote tech, 1 Hybrid tech, 1 Onsite tech, 1 Remote sales)
    def ats_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://kiterobotics.com/careers":
            return httpx.Response(200, text='<a href="https://boards.greenhouse.io/kiterobotics">Open Roles</a>')
        if "boards-api.greenhouse.io/v1/boards/kiterobotics/jobs" in url:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 101,
                            "title": "Senior Backend Engineer (Java / Spring Boot)",
                            "absolute_url": "https://boards.greenhouse.io/kiterobotics/jobs/101",
                            "location": {"name": "Singapore (Remote)"},
                            "first_published": date.today().isoformat(),
                            "content": "<p>Build distributed microservices in Java 17, Spring Boot, MySQL, Redis, Docker, and Kubernetes on AWS.</p>" * 3,
                        },
                        {
                            "id": 102,
                            "title": "Senior Fullstack Engineer",
                            "absolute_url": "https://boards.greenhouse.io/kiterobotics/jobs/102",
                            "location": {"name": "Ho Chi Minh City (Hybrid)"},
                            "first_published": date.today().isoformat(),
                            "content": "<p>Build React 18, TypeScript, and Node.js dashboards in a hybrid team.</p>" * 3,
                        },
                        {
                            "id": 103,
                            "title": "Embedded Robotics Engineer (On-site)",
                            "absolute_url": "https://boards.greenhouse.io/kiterobotics/jobs/103",
                            "location": {"name": "San Francisco (On-site)"},
                            "first_published": date.today().isoformat(),
                            "content": "<p>On-site hardware lab role.</p>" * 3,
                        },
                        {
                            "id": 104,
                            "title": "Enterprise Account Executive",
                            "absolute_url": "https://boards.greenhouse.io/kiterobotics/jobs/104",
                            "location": {"name": "Remote"},
                            "first_published": date.today().isoformat(),
                            "content": "<p>Close enterprise sales deals remotely.</p>" * 3,
                        },
                    ]
                },
            )
        return httpx.Response(404)

    batch = await create_crawl_batch(
        db_session,
        CrawlTriggerRequest(company_ids=["lead-kite-primary", "lead-kite-dup"], mode="ATS_FIRST", force=True),
        test_settings,
    )
    # Duplicate TalentX leads must collapse into 1 canonical crawl task!
    assert batch.companies_total == 1

    fetcher = SafeHttpFetcher(test_settings, transport=httpx.MockTransport(ats_handler), validate_dns=False)
    await execute_crawl_batch(
        db_session,
        batch.id,
        settings=test_settings,
        ats_client=DirectAtsClient(fetcher),
        openai_provider=OpenAiWebSearchProvider(test_settings, fetcher=fetcher),
        budget_tracker=InMemoryAiBudgetTracker(),
    )

    # 3. Inspect batch progress endpoint
    batch_resp = await api_client.get(f"/api/v1/crawl/batches/{batch.id}", headers=HEADERS)
    assert batch_resp.status_code == 200
    bdata = batch_resp.json()
    assert bdata["status"] == "COMPLETED"
    assert bdata["ats_hits"] == 1
    assert bdata["ai_search_calls"] == 0
    assert bdata["jobs_discovered"] == 4
    assert bdata["jobs_imported"] == 2  # Remote + Hybrid tech only!
    assert bdata["jobs_filtered_out"] == 2  # Onsite + Account Executive filtered out!

    # 4. Pull jobs via JSON API (default filter: primary mapping only -> no duplicate company rows!)
    pull_resp = await api_client.get("/api/v1/jobs?limit=1", headers=HEADERS)
    assert pull_resp.status_code == 200
    page1 = pull_resp.json()
    assert page1["count"] == 1
    assert page1["has_more"] is True
    assert page1["items"][0]["company_id"] == "lead-kite-primary"
    assert page1["items"][0]["apollo_account_id"] == "6b0fdd80819ed6000cd5c7a0"

    pull_resp2 = await api_client.get(
        f"/api/v1/jobs?limit=10&cursor={page1['next_cursor']}", headers=HEADERS
    )
    assert pull_resp2.status_code == 200
    page2 = pull_resp2.json()
    assert page2["count"] == 1
    assert page2["has_more"] is False

    all_items = page1["items"] + page2["items"]
    work_types = {item["work_type"] for item in all_items}
    assert work_types == {"Remote", "Hybrid"}
    remote_item = next(i for i in all_items if i["work_type"] == "Remote")
    assert remote_item["featured"] is True

    # 5. Export CSV compatible 1-to-1 with TalentX PublicJobCsvImportService
    csv_resp = await api_client.get("/api/v1/jobs/export.csv", headers=HEADERS)
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(rows) == 2
    assert list(rows[0].keys()) == [
        "Job ID",
        "Company ID",
        "Company Name",
        "Job Title",
        "Job URL",
        "Location",
        "Work Type",
        "JD Source",
        "JD Checked",
        "Featured (Yes/No)",
        "Job Description",
    ]
    assert rows[0]["Company ID"] == "6b0fdd80819ed6000cd5c7a0"
    assert {r["Featured (Yes/No)"] for r in rows} == {"Yes", "No"}
