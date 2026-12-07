import httpx
import pytest

from app.crawlers.ats_client import DirectAtsClient, detect_ats_from_text
from app.crawlers.safe_fetcher import SafeHttpFetcher
from app.security import SsrfBlockedError, validate_url_syntax


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com/jobs",
        "file:///etc/passwd",
        "https://localhost/admin",
        "https://127.0.0.1/secret",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.12/internal",
        "https://192.168.1.5/router",
        "https://metadata.internal/token",
        "https://example.com:8080/jobs",
    ],
)
def test_ssrf_blocks_disallowed_urls(bad_url: str):
    with pytest.raises(SsrfBlockedError):
        validate_url_syntax(bad_url)


def test_detect_ats_patterns():
    assert detect_ats_from_text('<a href="https://boards.greenhouse.io/kiterobotics">Jobs</a>').provider == "GREENHOUSE"
    assert detect_ats_from_text("https://jobs.lever.co/acme-ai/123").slug == "acme-ai"
    assert detect_ats_from_text("https://jobs.ashbyhq.com/linear").provider == "ASHBY"
    assert detect_ats_from_text("https://apply.workable.com/nimbus/").provider == "WORKABLE"
    assert detect_ats_from_text("https://jobs.smartrecruiters.com/AcmeCorp").provider == "SMARTRECRUITERS"


async def test_greenhouse_and_lever_fetch(test_settings):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "boards-api.greenhouse.io/v1/boards/kite/jobs" in url:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 1001,
                            "title": "Senior Backend Engineer",
                            "absolute_url": "https://boards.greenhouse.io/kite/jobs/1001",
                            "location": {"name": "Remote - APAC"},
                            "first_published": "2026-12-05T08:00:00Z",
                            "content": "<p>Build distributed microservices with Java 17, Spring Boot, MySQL, Redis, and AWS for kite.io.</p>" * 3,
                        }
                    ]
                },
            )
        if "api.lever.co/v0/postings/acme" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "abc-1",
                        "text": "Staff AI Engineer",
                        "hostedUrl": "https://jobs.lever.co/acme/abc-1",
                        "workplaceType": "hybrid",
                        "categories": {"location": "Singapore"},
                        "descriptionPlain": "Own LLM evaluation pipelines and production inference services at acme.io." * 3,
                        "createdAt": 1796428800000,
                    }
                ],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    fetcher = SafeHttpFetcher(test_settings, transport=transport, validate_dns=False)
    client = DirectAtsClient(fetcher)

    gh_jobs = await client.fetch_jobs("GREENHOUSE", "kite", "kite.io")
    assert len(gh_jobs) == 1
    assert gh_jobs[0].jd_source == "Greenhouse"
    assert gh_jobs[0].work_type == "Remote"
    assert gh_jobs[0].jd_completeness == "FULL"
    assert gh_jobs[0].external_native_id == "gh:kite:1001"

    lv_jobs = await client.fetch_jobs("LEVER", "acme", "acme.io")
    assert len(lv_jobs) == 1
    assert lv_jobs[0].jd_source == "Lever"
    assert lv_jobs[0].work_type == "Hybrid"
    assert lv_jobs[0].external_native_id == "lv:acme:abc-1"
