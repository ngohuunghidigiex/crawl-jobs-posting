import json

import httpx

from app.crawlers.agent_browser import AgentBrowserClient, RenderedPage, _parse_eval_page_output
from app.crawlers.openai_web_search import OpenAiWebSearchProvider
from app.crawlers.safe_fetcher import SafeHttpFetcher
from app.crawlers.web_discovery import WebDiscoveryClient, detect_ats_from_urls


class _FakeBrowserClient(AgentBrowserClient):
    def __init__(self, settings, pages: dict[str, RenderedPage]):
        super().__init__(settings, validate_dns=False)
        self._pages = pages
        self.called_urls: list[str] = []

    @property
    def is_available(self) -> bool:
        return bool(self.settings.agent_browser_enabled)

    async def render_page(self, url: str) -> RenderedPage | None:
        self.called_urls.append(url)
        return self._pages.get(url)


def test_parse_eval_page_output_handles_double_encoded_json_and_filters_unsafe_links():
    inner = json.dumps(
        {
            "url": "https://spa-corp.ai/careers",
            "title": "Careers at SPA Corp",
            "text": "Open engineering positions at SPA Corp.",
            "links": [
                {"href": "/careers/staff-python", "text": "Staff Python Engineer (Remote)"},
                {"href": "http://127.0.0.1/admin", "text": "Internal SSRF"},
                {"href": "javascript:void(0)", "text": "Noop"},
            ],
        }
    )
    # agent-browser eval commonly outputs a JSON-encoded string
    stdout = json.dumps(inner)
    parsed = _parse_eval_page_output(stdout, fallback_url="https://spa-corp.ai/careers")
    assert parsed is not None
    assert parsed.url == "https://spa-corp.ai/careers"
    assert parsed.title == "Careers at SPA Corp"
    assert parsed.links == [
        ("https://spa-corp.ai/careers/staff-python", "Staff Python Engineer (Remote)")
    ]


def test_detect_ats_from_urls_finds_hidden_ats_board():
    urls = [
        "https://spa-corp.ai/careers",
        "https://jobs.ashbyhq.com/spa-corp/12345",
    ]
    assert detect_ats_from_urls(urls) == ("ASHBY", "spa-corp")


async def test_spa_career_page_falls_back_to_agent_browser_and_unlocks_ats(test_settings):
    cfg = test_settings.model_copy(
        update={
            "agent_browser_enabled": True,
            "jina_reader_enabled": False,
            "tavily_api_key": "",
            "serper_api_key": "",
        }
    )

    def site_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://spa-corp.ai/careers":
            # Empty React SPA shell (<80 chars clean text)
            return httpx.Response(200, text="<html><body><div id='root'></div></body></html>")
        if url == "https://spa-corp.ai/careers/ai-engineer":
            return httpx.Response(200, text="<html><body><div id='root'></div></body></html>")
        return httpx.Response(404)

    fake_browser = _FakeBrowserClient(
        cfg,
        pages={
            "https://spa-corp.ai/careers": RenderedPage(
                url="https://spa-corp.ai/careers",
                title="SPA Corp Careers",
                text="Join our fully remote engineering team building AI agents and distributed systems." * 3,
                links=[
                    ("https://spa-corp.ai/careers/ai-engineer", "Senior AI Engineer (Remote)"),
                    ("https://boards.greenhouse.io/spacorp", "All Greenhouse Openings"),
                ],
            ),
            "https://spa-corp.ai/careers/ai-engineer": RenderedPage(
                url="https://spa-corp.ai/careers/ai-engineer",
                title="Senior AI Engineer",
                text="We are hiring a Senior AI Engineer (100% Remote) to build Python LLM pipelines and FastAPI services." * 4,
                links=[],
            ),
        },
    )

    fetcher = SafeHttpFetcher(cfg, transport=httpx.MockTransport(site_handler), validate_dns=False)
    wd = WebDiscoveryClient(cfg, fetcher=fetcher, browser_client=fake_browser)

    pages = await wd.collect_company_sources(
        company_name="SPA Corp",
        canonical_domain="spa-corp.ai",
        linkedin_slug="spa-corp",
    )
    kinds = {p.source_kind for p in pages}
    assert "SPA_CAREER_INDEX" in kinds
    assert "SPA_JOB_PAGE" in kinds
    assert wd.last_detected_ats == ("GREENHOUSE", "spacorp")
    assert "https://spa-corp.ai/careers" in fake_browser.called_urls
    assert "https://spa-corp.ai/careers/ai-engineer" in fake_browser.called_urls


async def test_multi_search_providers_merges_tavily_serper_exa_and_searxng_with_dedup(test_settings):
    cfg = test_settings.model_copy(
        update={
            "openai_base_url": "https://api.vcodex.ai/v1",
            "openai_model": "qwen/deepseek-v4.1-flash",
            "tavily_api_key": "tvly-test",
            "serper_api_key": "serper-test",
            "exa_api_key": "exa-test",
            "searxng_base_url": "https://search.internal.local",
            "multi_search_providers": True,
            "agent_browser_enabled": False,
            "jina_reader_enabled": False,
        }
    )
    assert cfg.active_search_provider == "tavily+serper+exa+searxng+careers"

    def search_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.tavily.com" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://acme.ai/careers/role-1",
                            "title": "Backend Engineer",
                            "content": "Remote Python backend role from Tavily.",
                        }
                    ]
                },
            )
        if "google.serper.dev" in url:
            return httpx.Response(
                200,
                json={
                    "organic": [
                        {
                            "link": "https://acme.ai/careers/role-1",  # duplicate of Tavily
                            "title": "Backend Engineer",
                            "snippet": "Duplicate snippet from Serper.",
                        },
                        {
                            "link": "https://www.linkedin.com/jobs/view/999",
                            "title": "DevOps Engineer at Acme",
                            "snippet": "Hybrid DevOps role from Serper.",
                        },
                    ]
                },
            )
        if "api.exa.ai" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://wellfound.com/jobs/777",
                            "title": "AI Engineer at Acme",
                            "text": "Remote AI Engineer role from Exa.",
                        }
                    ]
                },
            )
        if "search.internal.local" in url:
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://jobs.lever.co/acme/abc",
                            "title": "Staff SRE",
                            "content": "Remote Staff SRE role from SearXNG.",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    fetcher = SafeHttpFetcher(cfg, transport=httpx.MockTransport(lambda _: httpx.Response(404)), validate_dns=False)
    wd = WebDiscoveryClient(cfg, fetcher=fetcher, transport=httpx.MockTransport(search_handler))

    pages = await wd.collect_company_sources(
        company_name="Acme",
        canonical_domain=None,
        linkedin_slug="acme",
    )
    urls = [p.url for p in pages]
    # 4 unique URLs across all 4 providers (Serper duplicate of role-1 deduplicated)
    assert len(urls) == 4
    assert "https://acme.ai/careers/role-1" in urls
    assert "https://www.linkedin.com/jobs/view/999" in urls
    assert "https://wellfound.com/jobs/777" in urls
    assert "https://jobs.lever.co/acme/abc" in urls
    assert wd.last_detected_ats == ("LEVER", "acme")


async def test_jina_reader_fallback_upgrades_snippet_jd_when_static_and_browser_unavailable(test_settings):
    cfg = test_settings.model_copy(
        update={
            "agent_browser_enabled": False,
            "jina_reader_enabled": True,
        }
    )

    def jina_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://r.jina.ai/https://acme.ai/careers/spa-role":
            return httpx.Response(
                200,
                text="Title: Staff Rust Engineer\n\n"
                + "Build high-throughput distributed systems in Rust and Kubernetes remotely across APAC and EU timezones. " * 6,
            )
        return httpx.Response(404)

    fetcher = SafeHttpFetcher(cfg, transport=httpx.MockTransport(lambda _: httpx.Response(403)), validate_dns=False)
    wd = WebDiscoveryClient(cfg, fetcher=fetcher, transport=httpx.MockTransport(jina_handler))
    provider = OpenAiWebSearchProvider(cfg, fetcher=fetcher, web_discovery=wd)

    enriched = await provider._try_enrich_jd_from_url("https://acme.ai/careers/spa-role")
    assert enriched is not None
    assert "Staff Rust Engineer" in enriched
    assert "distributed systems" in enriched

    # Blocked hosts (LinkedIn) must never be sent to Jina Reader
    assert await provider._try_enrich_jd_from_url("https://www.linkedin.com/jobs/view/123") is None


async def test_chunked_parallel_extraction_preserves_careers_and_search_jobs_without_truncation(
    test_settings,
):
    from app.crawlers.web_discovery import DiscoveredPage

    cfg = test_settings.model_copy(
        update={
            "openai_base_url": "https://api.vcodex.ai/v1",
            "openai_model": "qwen/deepseek-v4.1-flash",
            "ai_api_mode": "auto",
            "agent_browser_enabled": False,
            "jina_reader_enabled": False,
        }
    )

    career_pages = [
        DiscoveredPage(
            url=f"https://acme.ai/careers/page-{i}",
            source_kind="CAREER_INDEX",
            title=f"Careers {i}",
            text="Engineering careers overview " * 250,
        )
        for i in range(4)
    ]
    search_pages = [
        DiscoveredPage(
            url=f"https://acme.ai/careers/role-{i}",
            source_kind="SEARCH_SNIPPET",
            title=f"Engineer Role {i}",
            text=f"Remote Python AI Engineer role {i} at Acme AI.",
        )
        for i in range(14)
    ]

    class _StubDiscovery(WebDiscoveryClient):
        async def collect_company_sources(self, **kwargs):
            return [*career_pages, *search_pages]

    llm_calls = 0

    def vcodex_handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        body = json.loads(request.content.decode())
        prompt = body["messages"][1]["content"]
        jobs = []
        if "CAREER_INDEX" in prompt:
            jobs.append(
                {
                    "job_title": "Staff Platform Engineer",
                    "job_url": "https://acme.ai/careers/page-0",
                    "location": "Remote",
                    "work_type": "Remote",
                    "jd_source": "Company Careers",
                    "posted_date": "2026-12-10",
                    "job_description": "Remote platform role building Kubernetes and Go services." * 8,
                    "jd_completeness": "FULL",
                    "company_match_confidence": "HIGH",
                    "match_evidence": "careers page",
                }
            )
        for i in range(14):
            u = f"https://acme.ai/careers/role-{i}"
            if u in prompt:
                jobs.append(
                    {
                        "job_title": f"Senior AI Engineer {i}",
                        "job_url": u,
                        "location": "Remote",
                        "work_type": "Remote",
                        "jd_source": "Web Search",
                        "posted_date": "2026-12-10",
                        "job_description": f"Remote Python AI Engineer role {i} building LLM agents." * 8,
                        "jd_completeness": "FULL",
                        "company_match_confidence": "HIGH",
                        "match_evidence": "search snippet",
                    }
                )
        return httpx.Response(201, json={"choices": [{"message": {"content": json.dumps({"jobs": jobs})}}]})

    fetcher = SafeHttpFetcher(cfg, transport=httpx.MockTransport(lambda _: httpx.Response(404)), validate_dns=False)
    wd = _StubDiscovery(cfg, fetcher=fetcher)
    provider = OpenAiWebSearchProvider(
        cfg,
        fetcher=fetcher,
        transport=httpx.MockTransport(vcodex_handler),
        web_discovery=wd,
    )

    cands = await provider.discover_jobs(
        company_name="Acme AI",
        canonical_domain="acme.ai",
        website="https://acme.ai",
        linkedin_url="https://www.linkedin.com/company/acme-ai",
        linkedin_slug="acme-ai",
        max_jobs=15,
    )
    # 1 career chunk + 2 search chunks (10 + 4 snippets) = 3 parallel calls -> all 15 unique jobs preserved!
    assert llm_calls == 3
    assert len(cands) == 15
    urls = {c.job_url for c in cands}
    assert "https://acme.ai/careers/page-0" in urls
    assert "https://acme.ai/careers/role-13" in urls


async def test_vcodex_native_web_search_sends_both_tools_and_no_store_header(test_settings):
    cfg = test_settings.model_copy(
        update={
            "openai_base_url": "https://api.vcodex.ai/v1",
            "openai_api_key": "sk-vcodex-test",
            "vcodex_web_search_enabled": True,
            "vcodex_web_search_model": "qwen/qwen3.8-flash",
            "vcodex_web_search_max_urls": 4,
            "multi_search_providers": True,
        }
    )
    assert cfg.is_vcodex_web_search_active is True
    assert "vcodex_native" in cfg.configured_search_providers
    assert cfg.active_search_provider == "vcodex_native+careers"

    def vcodex_responses_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.vcodex.ai/v1/responses"
        assert request.headers.get("X-VCodex-Cache") == "no-store"
        body = json.loads(request.content.decode())
        assert body["model"] == "qwen/qwen3.8-flash"
        assert body["tools"] == [{"type": "web_search"}, {"type": "web_extractor"}]
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "output_text": "Verified 2 open engineering listings at Stripe.",
                "search_info": {
                    "status": "verified",
                    "search_results": [
                        {
                            "index": 1,
                            "url": "https://stripe.com/careers/listing/ai-engineer/8144196",
                            "title": "AI Engineer",
                        },
                        {
                            "index": 2,
                            "url": "http://127.0.0.1/blocked-ssrf",
                            "title": "Should be blocked",
                        },
                    ],
                },
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Verified 2 open engineering listings.",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://stripe.com/careers/listing/integration-engineer/8203973",
                                        "title": "Integration Engineer",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        )

    def site_handler(request: httpx.Request) -> httpx.Response:
        if "8144196" in str(request.url):
            return httpx.Response(
                200,
                text="<html><body><main><h1>AI Engineer</h1><p>Remote engineering role at Stripe building AI infrastructure.</p>"
                * 6
                + "</main></body></html>",
            )
        return httpx.Response(404)

    fetcher = SafeHttpFetcher(cfg, transport=httpx.MockTransport(site_handler), validate_dns=False)
    wd = WebDiscoveryClient(cfg, fetcher=fetcher, transport=httpx.MockTransport(vcodex_responses_handler))

    pages = await wd.collect_company_sources(
        company_name="Stripe",
        canonical_domain="stripe.com",
        linkedin_slug="stripe",
    )
    urls = [p.url for p in pages]
    assert "https://stripe.com/careers/listing/ai-engineer/8144196" in urls
    assert "https://stripe.com/careers/listing/integration-engineer/8203973" in urls
    assert "http://127.0.0.1/blocked-ssrf" not in urls
    ai_page = next(p for p in pages if "8144196" in p.url)
    assert "AI infrastructure" in ai_page.text
