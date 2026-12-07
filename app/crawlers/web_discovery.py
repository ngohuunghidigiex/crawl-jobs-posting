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

CAREER_SUBDOMAINS = (
    "jobs",
    "careers",
)

JOB_LINK_HINT_RE = re.compile(
    r"(/jobs?/|/careers?/|/positions?/|/openings?/|/roles?/|/apply/|"
    r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|"
    r"breezy\.hr|recruitee\.com|myworkdayjobs\.com|rippling\.com|wellfound\.com|linkedin\.com/jobs)",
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
        category_links: list[str] = []

        entry_urls = [f"https://{canonical_domain}{path}" for path in CAREER_ENTRY_PATHS]
        entry_urls.extend(f"https://{sub}.{canonical_domain}" for sub in CAREER_SUBDOMAINS)

        def _extract_links(base_url: str, soup: BeautifulSoup) -> tuple[list[tuple[str, str]], list[str]]:
            jobs_found: list[tuple[str, str]] = []
            cats_found: list[str] = []
            for anchor in soup.find_all("a", href=True):
                href = str(anchor["href"]).strip()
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
                link_text = " ".join(anchor.get_text(" ", strip=True).split())[:200]
                jobs_found.append((abs_url, link_text))
            return jobs_found, cats_found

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
                # Ignore empty SPA shells (e.g. root index.html returning 200 for unknown routes)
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

            # Stop scanning fallback entry URLs once we found a real careers index with links or content
            if jobs_found or cats_found:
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
        candidate_job_links.sort(
            key=lambda pair: (
                0 if TECH_LINK_PRIORITY_RE.search(f"{pair[1]} {urlparse(pair[0]).path}") else 1,
            )
        )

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
