import logging
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import Settings, get_settings
from app.crawlers.safe_fetcher import SafeHttpFetcher, html_to_clean_text
from app.normalization import canonicalize_url
from app.security import SsrfBlockedError, validate_url_syntax

logger = logging.getLogger(__name__)

CAREER_ENTRY_PATHS = (
    "/careers",
    "/jobs",
    "/join",
    "/join-us",
    "/about/careers",
    "/company/careers",
)

JOB_LINK_HINT_RE = re.compile(
    r"(/jobs?/|/careers?/|/positions?/|/openings?/|/roles?/|/apply/|"
    r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|"
    r"breezy\.hr|recruitee\.com|myworkdayjobs\.com|rippling\.com|wellfound\.com|linkedin\.com/jobs)",
    re.IGNORECASE,
)

SKIP_LINK_EXT_RE = re.compile(r"\.(pdf|png|jpg|jpeg|svg|webp|gif|css|js|ico|zip|mp4)$", re.IGNORECASE)


@dataclass(slots=True)
class DiscoveredPage:
    url: str
    source_kind: str  # CAREER_INDEX | JOB_PAGE | SEARCH_SNIPPET
    title: str
    text: str


class WebDiscoveryClient:
    """
    Sanctioned, SSRF-guarded web acquisition used alongside Chat-Completions LLMs (such as VCodex)
    that do not have built-in web browsing:
      1. Crawls the company's own /careers & /jobs pages and follows discovered job links.
      2. Optionally queries Tavily API (TAVILY_API_KEY) or Serper API (SERPER_API_KEY) for
         multi-platform job postings (LinkedIn, Indeed, Wellfound, Workday, etc.).
    """

    def __init__(
        self,
        settings: Settings | None = None,
        fetcher: SafeHttpFetcher | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.fetcher = fetcher or SafeHttpFetcher(self.settings)
        self.transport = transport

    async def collect_company_sources(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
    ) -> list[DiscoveredPage]:
        pages: list[DiscoveredPage] = []
        seen_urls: set[str] = set()

        # 1. Company's own career pages + linked job detail pages
        if canonical_domain:
            career_pages = await self._crawl_company_careers(canonical_domain, seen_urls)
            pages.extend(career_pages)

        # 2. Optional sanctioned multi-platform web search (Tavily or Serper)
        if self.settings.tavily_api_key.strip():
            search_pages = await self._search_tavily(company_name, canonical_domain, linkedin_slug, seen_urls)
            pages.extend(search_pages)
        elif self.settings.serper_api_key.strip():
            search_pages = await self._search_serper(company_name, canonical_domain, linkedin_slug, seen_urls)
            pages.extend(search_pages)

        return pages

    async def _crawl_company_careers(
        self, canonical_domain: str, seen_urls: set[str]
    ) -> list[DiscoveredPage]:
        discovered: list[DiscoveredPage] = []
        candidate_job_links: list[tuple[str, str]] = []

        for path in CAREER_ENTRY_PATHS:
            url = f"https://{canonical_domain}{path}"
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
            if clean_text:
                discovered.append(
                    DiscoveredPage(
                        url=final_url,
                        source_kind="CAREER_INDEX",
                        title=page_title,
                        text=clean_text,
                    )
                )

            # Extract candidate job links from the careers page
            for anchor in soup.find_all("a", href=True):
                href = str(anchor["href"]).strip()
                if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
                    continue
                abs_url = urljoin(final_url, href)
                if SKIP_LINK_EXT_RE.search(urlparse(abs_url).path):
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
                link_text = " ".join(anchor.get_text(" ", strip=True).split())[:200]
                candidate_job_links.append((abs_url, link_text))

            # Stop scanning fallback entry paths once we found a real careers index page
            if discovered:
                break

        # Fetch up to max_career_job_pages individual job detail pages
        fetched_count = 0
        for job_url, anchor_text in candidate_job_links:
            if fetched_count >= self.settings.max_career_job_pages:
                break
            canon = canonicalize_url(job_url)
            if canon in seen_urls:
                continue
            seen_urls.add(canon)
            host = (urlparse(job_url).hostname or "").lower()
            if any(h in host for h in ("linkedin.com", "indeed.com", "glassdoor.com")):
                discovered.append(
                    DiscoveredPage(
                        url=job_url,
                        source_kind="SEARCH_SNIPPET",
                        title=anchor_text or job_url,
                        text=f"Linked directly from official {canonical_domain} careers page: {anchor_text} ({job_url})",
                    )
                )
                continue
            try:
                final_url, html = await self.fetcher.get_text(job_url)
                text = html_to_clean_text(html, max_chars=7_000)
                if len(text) >= 150:
                    discovered.append(
                        DiscoveredPage(
                            url=final_url,
                            source_kind="JOB_PAGE",
                            title=anchor_text or final_url,
                            text=text,
                        )
                    )
                    fetched_count += 1
            except Exception as exc:
                logger.debug("Skipping detail page %s: %s", job_url, exc)

        return discovered

    async def _search_tavily(
        self,
        company_name: str,
        canonical_domain: str | None,
        linkedin_slug: str | None,
        seen_urls: set[str],
    ) -> list[DiscoveredPage]:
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
            if canon in seen_urls:
                continue
            seen_urls.add(canon)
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
        seen_urls: set[str],
    ) -> list[DiscoveredPage]:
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
            if canon in seen_urls:
                continue
            seen_urls.add(canon)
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
