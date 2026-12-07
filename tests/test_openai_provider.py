import json

import httpx

from app.crawlers.openai_web_search import OpenAiWebSearchProvider, parse_responses_jobs_payload
from app.crawlers.safe_fetcher import SafeHttpFetcher


def test_parse_responses_payload_supports_output_array():
    body = {
        "output": [
            {"type": "web_search_call", "status": "completed"},
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(
                            {
                                "jobs": [
                                    {
                                        "job_title": "Senior QA Automation Engineer",
                                        "job_url": "https://acme.ai/careers/qa-auto",
                                        "location": "Remote",
                                        "work_type": "Remote",
                                        "jd_source": "Company Careers",
                                        "posted_date": "2026-12-06",
                                        "job_description": "Playwright and API test automation.",
                                        "jd_completeness": "SNIPPET",
                                        "company_match_confidence": "HIGH",
                                        "match_evidence": "Hosted on acme.ai",
                                    }
                                ]
                            }
                        ),
                    }
                ],
            },
        ]
    }
    parsed = parse_responses_jobs_payload(body)
    assert len(parsed) == 1
    assert parsed[0]["job_title"] == "Senior QA Automation Engineer"


async def test_openai_web_search_enriches_open_career_page_and_blocks_bad_url(test_settings):
    def openai_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode())
        assert payload["tools"] == [{"type": "web_search"}]
        return httpx.Response(
            200,
            json={
                "output_text": json.dumps(
                    {
                        "jobs": [
                            {
                                "job_title": "Senior AI Engineer",
                                "job_url": "https://acme.ai/careers/senior-ai",
                                "location": "Remote",
                                "work_type": "Remote",
                                "jd_source": "Company Careers",
                                "posted_date": "2026-12-06",
                                "job_description": "Short snippet only.",
                                "jd_completeness": "SNIPPET",
                                "company_match_confidence": "MEDIUM",
                                "match_evidence": "Found on acme.ai",
                            },
                            {
                                "job_title": "Hallucinated Localhost Role",
                                "job_url": "http://127.0.0.1/internal-job",
                                "location": "Remote",
                                "work_type": "Remote",
                                "jd_source": "Web",
                                "posted_date": None,
                                "job_description": "Should be rejected by SSRF check.",
                                "jd_completeness": "SNIPPET",
                                "company_match_confidence": "HIGH",
                                "match_evidence": "invalid",
                            },
                        ]
                    }
                )
            },
        )

    def site_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://acme.ai/careers/senior-ai":
            return httpx.Response(
                200,
                text="<html><body><main><h1>Senior AI Engineer</h1>"
                + "<p>Design and deploy production LLM agents, RAG systems, evaluation harnesses, and Python FastAPI services remotely.</p>" * 4
                + "</main></body></html>",
            )
        return httpx.Response(404)

    fetcher = SafeHttpFetcher(test_settings, transport=httpx.MockTransport(site_handler), validate_dns=False)
    provider = OpenAiWebSearchProvider(
        test_settings,
        fetcher=fetcher,
        transport=httpx.MockTransport(openai_handler),
    )

    jobs = await provider.discover_jobs(
        company_name="Acme AI",
        canonical_domain="acme.ai",
        website="https://acme.ai",
        linkedin_url="https://www.linkedin.com/company/acme-ai",
        linkedin_slug="acme-ai",
    )
    assert len(jobs) == 1
    assert jobs[0].job_title == "Senior AI Engineer"
    # Enriched from career page HTML -> upgraded to FULL and HIGH confidence via domain match
    assert jobs[0].jd_completeness == "FULL"
    assert jobs[0].company_match_confidence == "HIGH"
    assert "RAG systems" in jobs[0].job_description
