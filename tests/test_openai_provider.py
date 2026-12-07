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


async def test_vcodex_chat_completions_mode_crawls_careers_and_extracts(test_settings):
    vcodex_settings = test_settings.model_copy(
        update={
            "openai_base_url": "https://api.vcodex.ai/v1",
            "openai_model": "vcodex/auto",
            "ai_api_mode": "auto",
        }
    )
    assert vcodex_settings.resolved_ai_mode == "chat_completions"

    def site_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://acme.ai/careers":
            return httpx.Response(
                200,
                text='<html><head><title>Careers at Acme AI</title></head><body>'
                '<a href="/careers/backend-eng">Senior Backend Engineer (Remote)</a></body></html>',
            )
        if url == "https://acme.ai/careers/backend-eng":
            return httpx.Response(
                200,
                text="<html><body><main><h1>Senior Backend Engineer</h1>"
                "<p>100% Remote role building Python FastAPI, PostgreSQL, Redis, and AWS distributed pipelines.</p>" * 4
                + "</main></body></html>",
            )
        return httpx.Response(404)

    def vcodex_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.vcodex.ai/v1/chat/completions"
        payload = json.loads(request.content.decode())
        assert payload["model"] == "vcodex/auto"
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
                                            "job_url": "https://acme.ai/careers/backend-eng",
                                            "location": "Remote",
                                            "work_type": "Remote",
                                            "jd_source": "Company Careers",
                                            "posted_date": "2026-12-07",
                                            "job_description": "100% Remote role building Python FastAPI, PostgreSQL, Redis, and AWS distributed pipelines." * 4,
                                            "jd_completeness": "FULL",
                                            "company_match_confidence": "HIGH",
                                            "match_evidence": "Hosted on official acme.ai/careers",
                                        },
                                        {
                                            "job_title": "Hallucinated External Job",
                                            "job_url": "https://unrelated-fake-site.com/job/999",
                                            "location": "Remote",
                                            "work_type": "Remote",
                                            "jd_source": "Web",
                                            "posted_date": None,
                                            "job_description": "Not present in crawled sources.",
                                            "jd_completeness": "SNIPPET",
                                            "company_match_confidence": "HIGH",
                                            "match_evidence": "fabricated",
                                        },
                                    ]
                                }
                            )
                        }
                    }
                ]
            },
        )

    fetcher = SafeHttpFetcher(vcodex_settings, transport=httpx.MockTransport(site_handler), validate_dns=False)
    provider = OpenAiWebSearchProvider(
        vcodex_settings,
        fetcher=fetcher,
        transport=httpx.MockTransport(vcodex_handler),
    )

    jobs = await provider.discover_jobs(
        company_name="Acme AI",
        canonical_domain="acme.ai",
        website="https://acme.ai",
        linkedin_url="https://www.linkedin.com/company/acme-ai",
        linkedin_slug="acme-ai",
    )
    assert len(jobs) == 1
    assert jobs[0].job_title == "Senior Backend Engineer"
    assert jobs[0].job_url == "https://acme.ai/careers/backend-eng"
    assert jobs[0].company_match_confidence == "HIGH"
    assert jobs[0].jd_completeness == "FULL"
