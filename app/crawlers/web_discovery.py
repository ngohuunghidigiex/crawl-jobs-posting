import asyncio
import logging
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import Settings, get_settings
from app.crawlers.agent_browser import AgentBrowserClient
from app.crawlers.ats_client import ATS_URL_PATTERNS
from app.crawlers.safe_fetcher import SafeHttpFetcher, html_to_clean_text
from app.normalization import canonicalize_url
from app.security import SsrfBlockedError, validate_public_url, validate_url_syntax

logger = logging.getLogger(__name__)

CAREER_ENTRY_PATHS = (
    "/careers",
    "/jobs",
    "/join",
    "/join-us",
    "/about/careers",
    "/company/careers",
)

CAREER_SUBDOMAINS = (
    "jobs",
    "careers",
)

SPA_FALLBACK_ENTRY_PATHS = (
    "/careers",
    "/jobs",
)

JOB_LINK_HINT_RE = re.compile(
    r"(/jobs?/|/careers?/|/positions?/|/openings?/|/roles?/|/apply/|"
    r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|"
    r"breezy\.hr|recruitee\.com|pinpointhq\.com|myworkdayjobs\.com|rippling\.com|"
    r"wellfound\.com|linkedin\.com/jobs)",
    re.IGNORECASE,
)

TECH_CATEGORY_PATH_RE = re.compile(
    r"/(?:jobs?|careers?)/(?:development|engineering|software|tech|technology|data-analytics|data|ai|devops|infrastructure|security|product-engineering)/?$",
    re.IGNORECASE,
)

TECH_LINK_PRIORITY_RE = re.compile(
    r"\b(engineer|developer|devops|sre|backend|frontend|full[\s-]?stack|python|java|golang|rust|node|react|typescript|"
    r"mobile|ios|android|cloud|kubernetes|security|data|machine[\s-]?learning|ai|llm|qa|automation|architect|platform|firmware|tech[\s-]?lead)\b",
    re.IGNORECASE,
)

NON_TECH_LINK_SKIP_RE = re.compile(
    r"/(?:writing|marketing|sales|virtual-assistance|hr|finance|legal|operations|support|customer-success)/?$",
    re.IGNORECASE,
)

NON_EN_LOCALE_RE = re.compile(r"^/(?:sw|fr|es|de|pt|it|nl|ja|ko|zh|ru|ar|vi|id|th)(?:/|$)", re.IGNORECASE)

SKIP_LINK_EXT_RE = re.compile(r"\.(pdf|png|jpg|jpeg|svg|webp|gif|css|js|ico|zip|mp4)$", re.IGNORECASE)

SKIP_RENDER_HOSTS = {
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "wellfound.com",
}


@dataclass(slots=True)
class DiscoveredPage:
    url: str
    source_kind: str  # CAREER_INDEX | JOB_PAGE | SPA_CAREER_INDEX | SPA_JOB_PAGE | JINA_READER | SEARCH_SNIPPET
    title: str
    text: str


def detect_ats_from_urls(urls: list[str]) -> tuple[str, str] | None:
    """Inspect discovered URLs (e.g. from SPA DOM or web search) for any public Layer-1 ATS board."""
    for url in urls:
        for provider, pattern in ATS_URL_PATTERNS:
            match = pattern.search(url)
            if match:
                slug = match.group(1).strip().strip("/")
                if slug:
                    return provider, slug
    return None


def _is_blocked_render_host(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == blocked or host.endswith(f".{blocked}") for blocked in SKIP_RENDER_HOSTS)


class WebDiscoveryClient:
    """
    Multi-layer, SSRF-guarded web acquisition used alongside Chat-Completions LLMs (such as VCodex):
      - Layer 2A: Fast static HTTP crawl of official `/careers` & `/jobs` pages + detail pages.
      - Layer 2B: Headless Chromium rendering via `vercel-labs/agent-browser` CLI for JS/SPA pages
                  when static HTML returns empty shells or misses job links.
      - Layer 2C: Optional Jina Reader (`r.jina.ai`) Markdown fallback when static + browser fail.
      - Layer 2D: Multi-provider web search (Tavily, Serper, Exa, SearXNG) merged & deduplicated.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        fetcher: SafeHttpFetcher | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        browser_client: AgentBrowserClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.fetcher = fetcher or SafeHttpFetcher(self.settings)
        self.transport = transport
        self.browser_client = browser_client or AgentBrowserClient(
            self.settings,
            validate_dns=self.fetcher.validate_dns,
        )
        self.last_detected_ats: tuple[str, str] | None = None

    async def collect_company_sources(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
    ) -> list[DiscoveredPage]:
        pages: list[DiscoveredPage] = []
        seen_urls: set[str] = set()
        self.last_detected_ats = None

        # Layer 2A + 2B + 2C: Official career pages + SPA browser / Jina fallbacks
        if canonical_domain:
            career_pages = await self._crawl_company_careers(canonical_domain, seen_urls)
            pages.extend(career_pages)

        # Layer 2D: Multi-provider sanctioned web search (Tavily, Serper, Exa, SearXNG)
        search_pages = await self._run_search_providers(
            company_name=company_name,
            canonical_domain=canonical_domain,
            linkedin_slug=linkedin_slug,
            seen_urls=seen_urls,
        )
        pages.extend(search_pages)
        if self.last_detected_ats is None:
            self.last_detected_ats = detect_ats_from_urls([p.url for p in pages])

        return pages

    async def fetch_rendered_text(self, url: str) -> str | None:
        """
        Best-effort fallback renderer (Layer 2B agent-browser -> Layer 2C Jina Reader) used to
        upgrade snippet JDs on JS/SPA pages into FULL text. Never runs on login-walled boards.
        """
        if _is_blocked_render_host(url):
            return None

        if self.browser_client.is_available:
            rendered = await self.browser_client.render_page(url)
            if rendered and len(rendered.text) >= 200:
                return rendered.text[:12_000]

        if self.settings.jina_reader_enabled:
            jina_page = await self._fetch_via_jina_reader(url)
            if jina_page and len(jina_page.text) >= 200:
                return jina_page.text[:12_000]

        return None

    async def _crawl_company_careers(
        self, canonical_domain: str, seen_urls: set[str]
    ) -> list[DiscoveredPage]:
        discovered: list[DiscoveredPage] = []
        candidate_job_links: list[tuple[str, str]] = []
        category_links: list[str] = []
        spa_candidate_urls: list[str] = []

        entry_urls = [f"https://{canonical_domain}{path}" for path in CAREER_ENTRY_PATHS]
        entry_urls.extend(f"https://{sub}.{canonical_domain}" for sub in CAREER_SUBDOMAINS)

        def _filter_links(
            base_url: str, raw_links: list[tuple[str, str]]
        ) -> tuple[list[tuple[str, str]], list[str]]:
            jobs_found: list[tuple[str, str]] = []
            cats_found: list[str] = []
            for href, label in raw_links:
                if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue
                abs_url = urljoin(base_url, href)
                path_part = urlparse(abs_url).path
                if SKIP_LINK_EXT_RE.search(path_part):
                    continue
                if NON_TECH_LINK_SKIP_RE.search(path_part) or NON_EN_LOCALE_RE.search(path_part):
                    continue
                try:
                    abs_url = validate_url_syntax(abs_url)
                except SsrfBlockedError:
                    continue
                if not JOB_LINK_HINT_RE.search(abs_url):
                    continue
                link_canon = canonicalize_url(abs_url)
                if link_canon in seen_urls:
                    continue
                if TECH_CATEGORY_PATH_RE.search(path_part):
                    cats_found.append(abs_url)
                    continue
                jobs_found.append((abs_url, " ".join(label.split())[:200]))
            return jobs_found, cats_found

        def _extract_links(base_url: str, soup: BeautifulSoup) -> tuple[list[tuple[str, str]], list[str]]:
            raw_links: list[tuple[str, str]] = []
            for anchor in soup.find_all("a", href=True):
                raw_links.append((str(anchor["href"]).strip(), anchor.get_text(" ", strip=True)))
            for iframe in soup.find_all("iframe", src=True):
                raw_links.append((str(iframe["src"]).strip(), "embedded-ats-iframe"))
            return _filter_links(base_url, raw_links)

        # ---- Layer 2A: Static HTTP crawl ----
        for url in entry_urls:
            try:
                final_url, html = await self.fetcher.get_text(url)
            except Exception as exc:
                logger.debug("Career path %s unavailable: %s", url, exc)
                continue

            canon = canonicalize_url(final_url)
            if canon in seen_urls:
                continue
            seen_urls.add(canon)

            soup = BeautifulSoup(html, "lxml")
            page_title = (soup.title.string.strip() if soup.title and soup.title.string else final_url)[:255]
            clean_text = html_to_clean_text(html, max_chars=8_000)
            jobs_found, cats_found = _extract_links(final_url, soup)
            if len(clean_text) < 80 and not jobs_found and not cats_found:
                # Likely a JS/SPA shell — record for Layer 2B headless browser rendering
                spa_candidate_urls.append(final_url)
                continue

            if clean_text:
                discovered.append(
                    DiscoveredPage(
                        url=final_url,
                        source_kind="CAREER_INDEX",
                        title=page_title,
                        text=clean_text,
                    )
                )
            candidate_job_links.extend(jobs_found)
            category_links.extend(cats_found)

            if not jobs_found and not cats_found:
                # Page returned static text (e.g. hero copy) but jobs may be loaded via client-side XHR
                spa_candidate_urls.append(final_url)
            else:
                break

        # ---- Layer 2B: Headless agent-browser fallback for JS/SPA career indexes ----
        browser_budget = self.settings.agent_browser_max_pages_per_company
        if not candidate_job_links and not category_links and self.browser_client.is_available:
            fallback_targets = list(dict.fromkeys(spa_candidate_urls))
            if not fallback_targets:
                fallback_targets = [
                    *(f"https://{canonical_domain}{p}" for p in SPA_FALLBACK_ENTRY_PATHS),
                    *(f"https://{sub}.{canonical_domain}" for sub in CAREER_SUBDOMAINS),
                ]
            for target_url in fallback_targets[: min(2, browser_budget)]:
                if browser_budget <= 0:
                    break
                browser_budget -= 1
                rendered = await self.browser_client.render_page(target_url)
                if not rendered:
                    continue
                rendered_canon = canonicalize_url(rendered.url)
                seen_urls.add(rendered_canon)
                jobs_found, cats_found = _filter_links(rendered.url, rendered.links)
                if len(rendered.text) >= 80:
                    # Replace shallow static copy or add SPA-rendered career index
                    discovered = [d for d in discovered if canonicalize_url(d.url) != rendered_canon]
                    discovered.append(
                        DiscoveredPage(
                            url=rendered.url,
                            source_kind="SPA_CAREER_INDEX",
                            title=rendered.title or rendered.url,
                            text=rendered.text[:8_000],
                        )
                    )
                candidate_job_links.extend(jobs_found)
                category_links.extend(cats_found)
                if jobs_found or cats_found:
                    logger.info(
                        "agent-browser unlocked %d job links on SPA careers page %s",
                        len(jobs_found),
                        rendered.url,
                    )
                    break

        # ---- Layer 2C: Jina Reader fallback when static + browser yielded no career pages ----
        if not discovered and not candidate_job_links and self.settings.jina_reader_enabled:
            jina_targets = list(dict.fromkeys(spa_candidate_urls)) or [
                f"https://{canonical_domain}/careers",
                f"https://{canonical_domain}/jobs",
            ]
            for target_url in jina_targets[:2]:
                jina_page = await self._fetch_via_jina_reader(target_url)
                if jina_page:
                    discovered.append(jina_page)
                    seen_urls.add(canonicalize_url(jina_page.url))
                    break

        # Expand up to 2 tech category index pages (e.g. /en/jobs/development, /en/jobs/data-analytics)
        seen_cats: set[str] = set()
        for cat_url in category_links:
            if len(seen_cats) >= 2:
                break
            cat_canon = canonicalize_url(cat_url)
            if cat_canon in seen_urls or cat_canon in seen_cats:
                continue
            seen_cats.add(cat_canon)
            seen_urls.add(cat_canon)
            try:
                final_url, html = await self.fetcher.get_text(cat_url)
            except Exception as exc:
                logger.debug("Skipping category page %s: %s", cat_url, exc)
                continue
            soup = BeautifulSoup(html, "lxml")
            jobs_found, _ = _extract_links(final_url, soup)
            candidate_job_links.extend(jobs_found)

        # Prioritize tech-looking links first so max_career_job_pages budget goes to engineering/tech JDs
        if self.last_detected_ats is None:
            self.last_detected_ats = detect_ats_from_urls([u for u, _ in candidate_job_links])
        candidate_job_links.sort(
            key=lambda pair: (
                0 if TECH_LINK_PRIORITY_RE.search(f"{pair[1]} {urlparse(pair[0]).path}") else 1,
            )
        )

        # Fetch up to max_career_job_pages individual job detail pages (Static -> agent-browser -> Jina)
        fetched_count = 0
        for job_url, anchor_text in candidate_job_links:
            if fetched_count >= self.settings.max_career_job_pages:
                break
            canon = canonicalize_url(job_url)
            if canon in seen_urls:
                continue
            seen_urls.add(canon)
            if _is_blocked_render_host(job_url):
                discovered.append(
                    DiscoveredPage(
                        url=job_url,
                        source_kind="SEARCH_SNIPPET",
                        title=anchor_text or job_url,
                        text=f"Linked directly from official {canonical_domain} careers page: {anchor_text} ({job_url})",
                    )
                )
                continue

            detail_page: DiscoveredPage | None = None
            # 1) Static HTTP fetch
            try:
                final_url, html = await self.fetcher.get_text(job_url)
                text = html_to_clean_text(html, max_chars=7_000)
                if len(text) >= 150:
                    detail_page = DiscoveredPage(
                        url=final_url,
                        source_kind="JOB_PAGE",
                        title=anchor_text or final_url,
                        text=text,
                    )
            except Exception as exc:
                logger.debug("Static detail fetch failed for %s: %s", job_url, exc)

            # 2) agent-browser fallback for JS-rendered job detail page
            if detail_page is None and browser_budget > 0 and self.browser_client.is_available:
                browser_budget -= 1
                rendered = await self.browser_client.render_page(job_url)
                if rendered and len(rendered.text) >= 150:
                    detail_page = DiscoveredPage(
                        url=rendered.url,
                        source_kind="SPA_JOB_PAGE",
                        title=anchor_text or rendered.title or rendered.url,
                        text=rendered.text[:7_000],
                    )

            # 3) Jina Reader fallback
            if detail_page is None and self.settings.jina_reader_enabled:
                jina_page = await self._fetch_via_jina_reader(job_url)
                if jina_page and len(jina_page.text) >= 150:
                    detail_page = jina_page

            if detail_page is not None:
                discovered.append(detail_page)
                fetched_count += 1

        return discovered

    async def _fetch_via_jina_reader(self, url: str) -> DiscoveredPage | None:
        """Layer 2C: Fetch clean LLM-ready Markdown via Jina Reader (`r.jina.ai`) after SSRF check."""
        if not self.settings.jina_reader_enabled or _is_blocked_render_host(url):
            return None
        try:
            safe_url = (
                await validate_public_url(url)
                if self.fetcher.validate_dns
                else validate_url_syntax(url)
            )
        except SsrfBlockedError:
            return None

        headers = {
            "Accept": "text/plain",
            "X-Return-Format": "markdown",
            "User-Agent": "TalentXJobCrawler/1.0 (+https://talentx.asia)",
        }
        if self.settings.jina_api_key.strip():
            headers["Authorization"] = f"Bearer {self.settings.jina_api_key.strip()}"

        endpoint = f"https://r.jina.ai/{safe_url}"
        try:
            async with httpx.AsyncClient(
                timeout=self.settings.jina_reader_timeout_seconds,
                transport=self.transport,
            ) as client:
                resp = await client.get(endpoint, headers=headers)
                if resp.status_code == 429:
                    logger.warning("Jina Reader rate-limited (429) for %s", safe_url)
                    return None
                resp.raise_for_status()
                text = resp.text.strip()
        except Exception as exc:
            logger.debug("Jina Reader failed for %s: %s", safe_url, exc)
            return None

        if len(text) < 150:
            return None

        # Reject Jina Reader error/404/DNS-failure wrapper pages so we don't waste an LLM call
        head_lower = text[:600].lower()
        if (
            "warning: target url returned error" in head_lower
            or "err_name_not_resolved" in head_lower
            or "warning: this page maybe not yet fully loaded" in head_lower
            and len(text) < 400
        ):
            logger.debug("Jina Reader returned error wrapper for %s", safe_url)
            return None

        title = safe_url
        for line in text.splitlines()[:5]:
            if line.lower().startswith("title:"):
                title = line.split(":", 1)[1].strip()[:255] or safe_url
                break
        return DiscoveredPage(
            url=safe_url,
            source_kind="JINA_READER",
            title=title,
            text=text[:7_000],
        )

    async def _run_search_providers(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str],
    ) -> list[DiscoveredPage]:
        """Layer 2D: Query all configured web search providers (Tavily, Serper, Exa, SearXNG) and dedup."""
        tasks: list[tuple[str, asyncio.Future | object]] = []
        coros: list = []

        if self.settings.tavily_api_key.strip():
            coros.append(self._search_tavily(company_name, canonical_domain, linkedin_slug))
        if self.settings.serper_api_key.strip():
            coros.append(self._search_serper(company_name, canonical_domain, linkedin_slug))
        if self.settings.exa_api_key.strip():
            coros.append(self._search_exa(company_name, canonical_domain, linkedin_slug))
        if self.settings.searxng_base_url.strip():
            coros.append(self._search_searxng(company_name, canonical_domain, linkedin_slug))
        if self.settings.is_vcodex_web_search_active:
            coros.append(self._search_vcodex_native(company_name, canonical_domain, linkedin_slug))

        if not coros:
            return []

        merged: list[DiscoveredPage] = []
        if self.settings.multi_search_providers:
            results = await asyncio.gather(*coros, return_exceptions=True)
            for res in results:
                if isinstance(res, list):
                    for page in res:
                        canon = canonicalize_url(page.url)
                        if canon in seen_urls:
                            continue
                        seen_urls.add(canon)
                        merged.append(page)
        else:
            for coro in coros:
                res = await coro
                if res:
                    for page in res:
                        canon = canonicalize_url(page.url)
                        if canon in seen_urls:
                            continue
                        seen_urls.add(canon)
                        merged.append(page)
                    break

        del tasks
        return merged

    async def _search_tavily(
        self,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str] | None = None,
    ) -> list[DiscoveredPage]:
        local_seen = seen_urls if seen_urls is not None else set()
        anchor = canonical_domain or linkedin_slug or company_name
        query = (
            f'"{company_name}" "{anchor}" '
            "(remote OR hybrid) (engineer OR developer OR AI OR QA OR DevOps OR architect) jobs"
        )
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                resp = await client.post(
                    "https://api.tavily.com/search",
                    json={
                        "api_key": self.settings.tavily_api_key.strip(),
                        "query": query,
                        "search_depth": "advanced",
                        "max_results": 10,
                        "include_raw_content": False,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("Tavily search failed for %s: %s", company_name, exc)
            return []

        pages: list[DiscoveredPage] = []
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            try:
                url = validate_url_syntax(url)
            except SsrfBlockedError:
                continue
            canon = canonicalize_url(url)
            if canon in local_seen:
                continue
            local_seen.add(canon)
            title = str(item.get("title") or url).strip()[:255]
            content = str(item.get("content") or "").strip()[:3000]
            if content:
                pages.append(
                    DiscoveredPage(
                        url=url,
                        source_kind="SEARCH_SNIPPET",
                        title=title,
                        text=content,
                    )
                )
        return pages

    async def _search_serper(
        self,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str] | None = None,
    ) -> list[DiscoveredPage]:
        local_seen = seen_urls if seen_urls is not None else set()
        anchor = canonical_domain or linkedin_slug or company_name
        query = f'"{company_name}" {anchor} (remote OR hybrid) (engineer OR developer OR AI OR QA OR DevOps) jobs'
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                resp = await client.post(
                    "https://google.serper.dev/search",
                    headers={"X-API-KEY": self.settings.serper_api_key.strip()},
                    json={"q": query, "num": 10},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("Serper search failed for %s: %s", company_name, exc)
            return []

        pages: list[DiscoveredPage] = []
        for item in data.get("organic") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("link") or "").strip()
            try:
                url = validate_url_syntax(url)
            except SsrfBlockedError:
                continue
            canon = canonicalize_url(url)
            if canon in local_seen:
                continue
            local_seen.add(canon)
            title = str(item.get("title") or url).strip()[:255]
            snippet = str(item.get("snippet") or "").strip()[:3000]
            if snippet:
                pages.append(
                    DiscoveredPage(
                        url=url,
                        source_kind="SEARCH_SNIPPET",
                        title=title,
                        text=snippet,
                    )
                )
        return pages

    async def _search_exa(
        self,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str] | None = None,
    ) -> list[DiscoveredPage]:
        """Optional Exa AI neural web search (same search engine used by Agent-Reach)."""
        local_seen = seen_urls if seen_urls is not None else set()
        anchor = canonical_domain or linkedin_slug or company_name
        query = f"{company_name} ({anchor}) open remote hybrid software AI engineer developer job postings"
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                resp = await client.post(
                    "https://api.exa.ai/search",
                    headers={"x-api-key": self.settings.exa_api_key.strip()},
                    json={
                        "query": query,
                        "numResults": 10,
                        "type": "auto",
                        "contents": {"text": {"maxCharacters": 2500}},
                    },
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("Exa search failed for %s: %s", company_name, exc)
            return []

        pages: list[DiscoveredPage] = []
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            try:
                url = validate_url_syntax(url)
            except SsrfBlockedError:
                continue
            canon = canonicalize_url(url)
            if canon in local_seen:
                continue
            local_seen.add(canon)
            title = str(item.get("title") or url).strip()[:255]
            content = str(item.get("text") or item.get("summary") or "").strip()[:3000]
            if content:
                pages.append(
                    DiscoveredPage(
                        url=url,
                        source_kind="SEARCH_SNIPPET",
                        title=title,
                        text=content,
                    )
                )
        return pages

    async def _search_searxng(
        self,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str] | None = None,
    ) -> list[DiscoveredPage]:
        """Optional self-hosted SearXNG JSON meta-search provider."""
        local_seen = seen_urls if seen_urls is not None else set()
        base = self.settings.searxng_base_url.strip().rstrip("/")
        anchor = canonical_domain or linkedin_slug or company_name
        query = f'"{company_name}" {anchor} (remote OR hybrid) (engineer OR developer OR AI OR QA OR DevOps) jobs'
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self.transport) as client:
                resp = await client.get(
                    f"{base}/search",
                    params={"q": query, "format": "json", "categories": "general", "language": "en"},
                )
                resp.raise_for_status()
                data = resp.json()
        except Exception as exc:
            logger.warning("SearXNG search failed for %s: %s", company_name, exc)
            return []

        pages: list[DiscoveredPage] = []
        for item in (data.get("results") or [])[:10]:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            try:
                url = validate_url_syntax(url)
            except SsrfBlockedError:
                continue
            canon = canonicalize_url(url)
            if canon in local_seen:
                continue
            local_seen.add(canon)
            title = str(item.get("title") or url).strip()[:255]
            content = str(item.get("content") or "").strip()[:3000]
            if content:
                pages.append(
                    DiscoveredPage(
                        url=url,
                        source_kind="SEARCH_SNIPPET",
                        title=title,
                        text=content,
                    )
                )
        return pages

    async def _search_vcodex_native(
        self,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str] | None = None,
    ) -> list[DiscoveredPage]:
        """
        Layer 2D-5: VCodex native `/v1/responses` using BOTH `web_search` and `web_extractor`
        tools with `X-VCodex-Cache: no-store` on a Qwen model (default `qwen/qwen3.8-flash`).
        Passing both tools enables VCodex's global search+extractor backend; verified URLs from
        `search_info.search_results` and `url_citation` annotations are returned as DiscoveredPages.
        """
        local_seen = seen_urls if seen_urls is not None else set()
        max_urls = self.settings.vcodex_web_search_max_urls
        allowed_wt = " or ".join(sorted(self.settings.allowed_work_type_set))
        target_hint = (
            f"{canonical_domain}/careers (or official ATS/job boards for {company_name})"
            if canonical_domain
            else f"{company_name} (LinkedIn: {linkedin_slug})"
            if linkedin_slug
            else company_name
        )
        prompt = (
            f"Search the web and return up to {max_urls} currently open {allowed_wt} "
            f"engineering, AI, data, QA, or DevOps job URLs on {target_hint}."
        )
        endpoint = f"{self.settings.openai_base_url.rstrip('/')}/responses"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key.strip()}",
            "Content-Type": "application/json",
            "X-VCodex-Cache": "no-store",
        }
        payload = {
            "model": self.settings.vcodex_web_search_model.strip() or "qwen/qwen3.8-flash",
            "tools": [{"type": "web_search"}, {"type": "web_extractor"}],
            "input": prompt,
        }
        data: object = None
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.vcodex_web_search_timeout_seconds),
                transport=self.transport,
            ) as client:
                for attempt in range(2):
                    resp = await client.post(endpoint, headers=headers, json=payload)
                    if resp.status_code in {429, 500, 502, 503, 504} and attempt == 0:
                        logger.warning(
                            "VCodex native web_search transient HTTP %d for %s, retrying once",
                            resp.status_code,
                            company_name,
                        )
                        await asyncio.sleep(1.5)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    break
        except Exception as exc:
            logger.warning("VCodex native web_search failed for %s: %s", company_name, exc)
            return []

        if not isinstance(data, dict):
            return []

        search_info = data.get("search_info") if isinstance(data.get("search_info"), dict) else {}
        if str(search_info.get("status") or "").lower() == "unavailable":
            logger.debug("VCodex native web_search returned status=unavailable for %s", company_name)
            return []

        # Collect verified URLs from search_info.search_results and output url_citation annotations
        url_titles: list[tuple[str, str]] = []
        for item in search_info.get("search_results") or []:
            if isinstance(item, dict) and item.get("url"):
                url_titles.append((str(item["url"]).strip(), str(item.get("title") or "").strip()))

        for out_item in data.get("output") or []:
            if not isinstance(out_item, dict):
                continue
            for content_item in out_item.get("content") or []:
                if not isinstance(content_item, dict):
                    continue
                for ann in content_item.get("annotations") or []:
                    if isinstance(ann, dict) and ann.get("url"):
                        url_titles.append(
                            (str(ann["url"]).strip(), str(ann.get("title") or "").strip())
                        )

        summary_text = str(data.get("output_text") or "").strip()[:3000]
        pages: list[DiscoveredPage] = []
        for raw_url, raw_title in url_titles:
            try:
                safe_url = validate_url_syntax(raw_url)
            except SsrfBlockedError:
                continue
            canon = canonicalize_url(safe_url)
            if canon in local_seen:
                continue
            local_seen.add(canon)

            title = (raw_title or safe_url)[:255]
            page_text = ""
            # Best-effort fast static fetch to turn verified search URL into rich JD text
            if not _is_blocked_render_host(safe_url):
                try:
                    _, html = await self.fetcher.get_text(safe_url)
                    fetched = html_to_clean_text(html, max_chars=5_000)
                    if len(fetched) >= 150:
                        page_text = fetched
                except Exception:
                    pass
            if not page_text:
                page_text = f"{title}\nURL: {safe_url}\n{summary_text}".strip()[:3000]

            pages.append(
                DiscoveredPage(
                    url=safe_url,
                    source_kind="SEARCH_SNIPPET",
                    title=title,
                    text=page_text,
                )
            )
        return pages
