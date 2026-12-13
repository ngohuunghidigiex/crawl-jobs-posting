import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.crawlers.safe_fetcher import SafeHttpFetcher, html_to_clean_text
from app.crawlers.types import RawJobCandidate
from app.crawlers.web_discovery import DiscoveredPage, WebDiscoveryClient, detect_ats_from_urls
from app.normalization import canonicalize_url, normalize_work_type
from app.security import SsrfBlockedError, validate_url_syntax

logger = logging.getLogger(__name__)

RETRYABLE_HTTP_STATUSES = {429, 500, 502, 503, 504, 520, 522, 524}


class AiBudgetExhaustedError(RuntimeError):
    """Raised when the daily AI call cap is reached right before an actual LLM call."""

# Domains that block anonymous server-side fetches with login walls or anti-bot pages
SKIP_ENRICH_HOSTS = {
    "linkedin.com",
    "indeed.com",
    "glassdoor.com",
    "ziprecruiter.com",
    "wellfound.com",
}

CRAWLED_JOBS_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "jobs": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_title": {"type": "string"},
                    "job_url": {"type": "string"},
                    "location": {"type": ["string", "null"]},
                    "work_type": {
                        "type": "string",
                        "enum": ["Remote", "Hybrid", "Onsite", "Unknown"],
                    },
                    "jd_source": {"type": "string"},
                    "posted_date": {"type": ["string", "null"]},
                    "job_description": {"type": "string"},
                    "jd_completeness": {
                        "type": "string",
                        "enum": ["FULL", "SNIPPET"],
                    },
                    "company_match_confidence": {
                        "type": "string",
                        "enum": ["HIGH", "MEDIUM", "LOW"],
                    },
                    "match_evidence": {"type": "string"},
                },
                "required": [
                    "job_title",
                    "job_url",
                    "location",
                    "work_type",
                    "jd_source",
                    "posted_date",
                    "job_description",
                    "jd_completeness",
                    "company_match_confidence",
                    "match_evidence",
                ],
            },
        }
    },
    "required": ["jobs"],
}

RESPONSES_SYSTEM_PROMPT = """You are a precise B2B job-posting research engine for TalentX.
Your task is to find currently OPEN job postings for ONE specific company across its official careers site, ATS boards (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Workday, Breezy), and public job boards (LinkedIn, Indeed, Wellfound, Glassdoor).

STRICT RULES:
1. ENTITY ACCURACY FIRST: Only include jobs that belong to the EXACT target company identified by the provided website domain and/or LinkedIn company URL. Do NOT confuse similarly named companies.
   - Set company_match_confidence = "HIGH" ONLY when the posting URL is on the company's own domain, linked from its official careers/ATS page, or clearly matches its LinkedIn company slug/domain.
   - Otherwise set "MEDIUM" or "LOW" and explain why in match_evidence.
2. ZERO HALLUCINATION:
   - Every job MUST have a real https:// job_url found via web_search. Never fabricate or guess URLs.
   - Do NOT invent job responsibilities or requirements. If you can read the full posting text, copy/clean it accurately and set jd_completeness = "FULL". If only a search snippet is accessible, keep only verified facts from the snippet and set jd_completeness = "SNIPPET".
3. FOCUS & FRESHNESS:
   - Prioritize Engineering, AI/ML, Data, QA/Test Automation, DevOps/Cloud, Security, Mobile, Product, and Technical Leadership roles.
   - Prioritize Remote and Hybrid positions (label work_type honestly: Remote, Hybrid, Onsite, or Unknown).
   - Skip clearly closed or expired postings; provide posted_date in YYYY-MM-DD format if visible, otherwise null.
   - Deduplicate identical roles if found on multiple boards, preferring the official company careers / ATS URL and fuller JD.
"""

CHAT_EXTRACTION_SYSTEM_PROMPT = """You are a strict, zero-hallucination job-posting extraction engine for TalentX.
You are given REAL web pages and/or search snippets already fetched for ONE target company.

STRICT RULES:
1. ONLY extract job postings explicitly present in the provided source pages. NEVER invent jobs, URLs, or requirements not present in the provided text.
2. ENTITY VERIFICATION: Verify each posting belongs to the exact target company (matching domain or LinkedIn slug).
   - Set company_match_confidence = "HIGH" when hosted on the company's own domain or explicitly verified to belong to this company; otherwise "MEDIUM" or "LOW".
3. Every job_url MUST be copied verbatim from the provided source URLs (must start with https://).
4. Set work_type to one of: "Remote", "Hybrid", "Onsite", "Unknown".
5. Set jd_completeness to "FULL" when full responsibilities/requirements are present in the source text, otherwise "SNIPPET".
6. Output ONLY a valid JSON object matching this exact structure:
{
  "jobs": [
    {
      "job_title": "string",
      "job_url": "https://...",
      "location": "string or null",
      "work_type": "Remote | Hybrid | Onsite | Unknown",
      "jd_source": "Company Careers | LinkedIn | Indeed | Greenhouse | Lever | Ashby | Web Search",
      "posted_date": "YYYY-MM-DD or null",
      "job_description": "cleaned job description from the source text",
      "jd_completeness": "FULL | SNIPPET",
      "company_match_confidence": "HIGH | MEDIUM | LOW",
      "match_evidence": "short reason why this matches the target company"
    }
  ]
}
If no open job postings are found in the sources, return {"jobs": []}.
"""


class OpenAiWebSearchProvider:
    """
    Layer 2 multi-platform AI job discovery supporting two modes seamlessly:
      1. `responses_web_search`: Native OpenAI Responses API (`/v1/responses`) with `web_search` tool.
      2. `chat_completions`: VCodex / OpenAI-compatible (`/v1/chat/completions`) combined with
         SSRF-guarded `WebDiscoveryClient` (official careers crawler + optional Tavily/Serper search).
    """

    def __init__(
        self,
        settings: Settings | None = None,
        fetcher: SafeHttpFetcher | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        web_discovery: WebDiscoveryClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.fetcher = fetcher or SafeHttpFetcher(self.settings)
        self.transport = transport
        self.web_discovery = web_discovery or WebDiscoveryClient(
            self.settings, fetcher=self.fetcher, transport=transport
        )
        self.last_detected_ats: tuple[str, str] | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.ai_web_search_enabled and self.settings.openai_api_key.strip())

    async def discover_jobs(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        website: str | None,
        linkedin_url: str | None,
        linkedin_slug: str | None,
        max_jobs: int | None = None,
        consume_budget: Callable[[], Awaitable[bool]] | None = None,
    ) -> list[RawJobCandidate]:
        if not self.is_configured:
            logger.info("AI job discovery skipped: OPENAI_API_KEY not configured or disabled")
            return []

        cap = max_jobs or self.settings.max_jobs_per_company
        self.last_detected_ats = None
        if self.settings.resolved_ai_mode == "responses_web_search":
            if consume_budget is not None and not await consume_budget():
                raise AiBudgetExhaustedError("Daily AI search cap reached")
            raw_items = await self._call_responses_web_search(
                company_name=company_name,
                canonical_domain=canonical_domain,
                website=website,
                linkedin_url=linkedin_url,
                linkedin_slug=linkedin_slug,
                cap=cap,
            )
            allowed_urls: set[str] | None = None
        else:
            pages = await self.web_discovery.collect_company_sources(
                company_name=company_name,
                canonical_domain=canonical_domain,
                linkedin_slug=linkedin_slug,
            )
            self.last_detected_ats = self.web_discovery.last_detected_ats or detect_ats_from_urls(
                [p.url for p in pages]
            )
            if not pages:
                logger.info("No crawlable career pages or search snippets found for %s", company_name)
                return []
            if consume_budget is not None and not await consume_budget():
                raise AiBudgetExhaustedError("Daily AI search cap reached")
            raw_items = await self._call_chat_completions_extractor(
                company_name=company_name,
                canonical_domain=canonical_domain,
                website=website,
                linkedin_url=linkedin_url,
                linkedin_slug=linkedin_slug,
                pages=pages,
                cap=cap,
            )
            allowed_urls = {p.url for p in pages}

        # Keep headroom above `cap` before Layer 3 Tech + Remote/Hybrid filtering;
        # job_dedup_service enforces max_jobs_per_company strictly on accepted inserts.
        normalize_limit = max(cap * 2, cap) if len(raw_items) > cap else cap
        return await self._normalize_candidates(
            raw_items[:normalize_limit],
            canonical_domain=canonical_domain,
            allowed_urls=allowed_urls,
        )

    async def _post_json_with_retry(
        self,
        endpoint: str,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """POST to LLM endpoint with bounded exponential backoff on transient 429/5xx/network errors."""
        max_retries = max(0, self.settings.llm_max_retries)
        last_exc: Exception | None = None
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.settings.openai_timeout_seconds),
            transport=self.transport,
        ) as client:
            for attempt in range(max_retries + 1):
                try:
                    resp = await client.post(endpoint, headers=headers, json=payload)
                    if resp.status_code in RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                        retry_after = _parse_retry_after_seconds(resp.headers.get("retry-after"))
                        delay = retry_after if retry_after is not None else min(1.0 * (2**attempt), 8.0)
                        logger.warning(
                            "Transient LLM HTTP %d on %s (attempt %d/%d), retrying in %.1fs",
                            resp.status_code,
                            endpoint,
                            attempt + 1,
                            max_retries + 1,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    resp.raise_for_status()
                    return resp.json()
                except (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError) as exc:
                    last_exc = exc
                    if attempt < max_retries:
                        delay = min(1.0 * (2**attempt), 8.0)
                        logger.warning(
                            "Transient LLM network error (%s) on %s (attempt %d/%d), retrying in %.1fs",
                            exc.__class__.__name__,
                            endpoint,
                            attempt + 1,
                            max_retries + 1,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise
        assert last_exc is not None
        raise last_exc

    async def _call_responses_web_search(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        website: str | None,
        linkedin_url: str | None,
        linkedin_slug: str | None,
        cap: int,
    ) -> list[dict[str, Any]]:
        allowed_wt = ", ".join(sorted(self.settings.allowed_work_type_set))
        user_prompt = (
            f"Find up to {cap} currently open technical job postings for this exact company:\n"
            f"- Company Name: {company_name}\n"
            f"- Official Website: {website or 'N/A'}\n"
            f"- Canonical Domain: {canonical_domain or 'N/A'}\n"
            f"- LinkedIn URL: {linkedin_url or 'N/A'}\n"
            f"- LinkedIn Slug: {linkedin_slug or 'N/A'}\n"
            f"- Target Work Types: {allowed_wt}\n"
            f"- Today's Date (UTC): {date.today().isoformat()}\n\n"
            'Return strictly valid JSON matching the schema. If no open matching jobs are found, return {"jobs": []}.'
        )
        payload = {
            "model": self.settings.openai_model,
            "tools": [{"type": "web_search"}],
            "input": [
                {"role": "system", "content": RESPONSES_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "crawled_company_jobs",
                    "strict": True,
                    "schema": CRAWLED_JOBS_JSON_SCHEMA,
                }
            },
        }
        endpoint = f"{self.settings.openai_base_url.rstrip('/')}/responses"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key.strip()}",
            "Content-Type": "application/json",
        }
        body = await self._post_json_with_retry(endpoint, headers=headers, payload=payload)
        return parse_responses_jobs_payload(body)

    async def _call_chat_completions_extractor(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        website: str | None,
        linkedin_url: str | None,
        linkedin_slug: str | None,
        pages: list[DiscoveredPage],
        cap: int,
    ) -> list[dict[str, Any]]:
        chunks = _partition_pages_for_extraction(pages)
        if len(chunks) == 1:
            return await self._extract_chunk_via_chat_completions(
                company_name=company_name,
                canonical_domain=canonical_domain,
                website=website,
                linkedin_url=linkedin_url,
                linkedin_slug=linkedin_slug,
                pages=chunks[0],
                cap=cap,
            )

        logger.info(
            "Running chunked parallel AI extraction for %s (%d pages across %d chunks)",
            company_name,
            len(pages),
            len(chunks),
        )
        results = await asyncio.gather(
            *(
                self._extract_chunk_via_chat_completions(
                    company_name=company_name,
                    canonical_domain=canonical_domain,
                    website=website,
                    linkedin_url=linkedin_url,
                    linkedin_slug=linkedin_slug,
                    pages=chunk,
                    cap=cap,
                )
                for chunk in chunks
            ),
            return_exceptions=True,
        )

        merged: list[dict[str, Any]] = []
        first_error: Exception | None = None
        succeeded = 0
        for res in results:
            if isinstance(res, Exception):
                if first_error is None:
                    first_error = res
                logger.warning("Chunk AI extraction failed for %s: %s", company_name, res)
            else:
                succeeded += 1
                merged.extend(res)

        if succeeded == 0 and first_error is not None:
            raise first_error

        return _dedup_and_rank_raw_items(merged)

    async def _extract_chunk_via_chat_completions(
        self,
        *,
        company_name: str,
        canonical_domain: str | None,
        website: str | None,
        linkedin_url: str | None,
        linkedin_slug: str | None,
        pages: list[DiscoveredPage],
        cap: int,
    ) -> list[dict[str, Any]]:
        allowed_wt = ", ".join(sorted(self.settings.allowed_work_type_set))
        is_search_chunk = all(p.source_kind == "SEARCH_SNIPPET" for p in pages)
        per_page_limit = 2_800 if is_search_chunk else 4_800
        chunk_char_budget = 28_000
        source_blocks: list[str] = []
        total_chars = 0
        for idx, page in enumerate(pages, start=1):
            remaining = chunk_char_budget - total_chars
            if remaining <= 400:
                break
            excerpt = page.text[: min(per_page_limit, remaining)]
            block = (
                f"--- SOURCE {idx} ({page.source_kind}) ---\n"
                f"URL: {page.url}\n"
                f"TITLE: {page.title}\n"
                f"CONTENT:\n{excerpt}\n"
            )
            source_blocks.append(block)
            total_chars += len(block)

        user_prompt = (
            f"Extract up to {cap} open technical job postings for this target company ONLY from the sources below:\n"
            f"- Company Name: {company_name}\n"
            f"- Official Website: {website or 'N/A'}\n"
            f"- Canonical Domain: {canonical_domain or 'N/A'}\n"
            f"- LinkedIn URL: {linkedin_url or 'N/A'}\n"
            f"- LinkedIn Slug: {linkedin_slug or 'N/A'}\n"
            f"- Target Work Types: {allowed_wt}\n"
            f"- Today's Date (UTC): {date.today().isoformat()}\n\n"
            + "\n".join(source_blocks)
        )

        payload = {
            "model": self.settings.openai_model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": CHAT_EXTRACTION_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }
        endpoint = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.settings.openai_api_key.strip()}",
            "Content-Type": "application/json",
        }
        body = await self._post_json_with_retry(endpoint, headers=headers, payload=payload)
        return parse_chat_completions_jobs_payload(body)

    async def _normalize_candidates(
        self,
        raw_items: list[dict[str, Any]],
        *,
        canonical_domain: str | None,
        allowed_urls: set[str] | None,
    ) -> list[RawJobCandidate]:
        enrich_sem = asyncio.Semaphore(5)

        async def _normalize_one(item: dict[str, Any]) -> RawJobCandidate | None:
            title = str(item.get("job_title") or "").strip()
            job_url = str(item.get("job_url") or "").strip()
            if not title or not job_url:
                return None
            try:
                job_url = validate_url_syntax(job_url)
            except SsrfBlockedError:
                logger.debug("Skipping invalid/non-https job URL from AI: %s", job_url)
                return None

            # Anti-hallucination URL check for chat_completions mode: URL must be from crawled sources or official domain
            if allowed_urls is not None and job_url not in allowed_urls:
                if not (canonical_domain and _url_matches_domain(job_url, canonical_domain)):
                    logger.debug("Skipping unverified URL not in fetched sources: %s", job_url)
                    return None

            jd_text = str(item.get("job_description") or "").strip()
            completeness = str(item.get("jd_completeness") or "SNIPPET").upper()
            if completeness not in {"FULL", "SNIPPET"}:
                completeness = "FULL" if len(jd_text) >= 400 else "SNIPPET"

            # Best-effort direct fetch (Static -> agent-browser -> Jina) to upgrade snippet JDs concurrently
            if completeness == "SNIPPET" or len(jd_text) < 350:
                async with enrich_sem:
                    enriched = await self._try_enrich_jd_from_url(job_url)
                if enriched and len(enriched) > len(jd_text) + 120:
                    jd_text = enriched
                    completeness = "FULL"

            source_label = str(
                item.get("jd_source") or _infer_source_label(job_url, canonical_domain)
            ).strip()
            if completeness == "SNIPPET" and "(snippet)" not in source_label.lower():
                source_label = f"{source_label} (Snippet)"

            confidence = str(item.get("company_match_confidence") or "LOW").upper()
            if confidence not in {"HIGH", "MEDIUM", "LOW"}:
                confidence = "LOW"
            if canonical_domain and _url_matches_domain(job_url, canonical_domain):
                confidence = "HIGH"

            location = str(item.get("location") or "").strip() or None
            work_type = normalize_work_type(
                item.get("work_type"), location=location, title=title, jd_text=jd_text
            )
            posted = _parse_date(item.get("posted_date"))
            evidence = str(item.get("match_evidence") or "").strip() or None

            return RawJobCandidate(
                job_title=title[:255],
                job_url=job_url[:1000],
                jd_source=source_label[:100],
                crawl_method="AI_WEB_SEARCH",
                job_description=jd_text or title,
                location=location[:255] if location else None,
                work_type=work_type,
                posted_date=posted,
                external_native_id=None,
                jd_completeness=completeness,
                company_match_confidence=confidence,
                match_evidence=evidence,
                source_prefix=_source_prefix(source_label),
            )

        normalized = await asyncio.gather(*(_normalize_one(item) for item in raw_items))
        return [c for c in normalized if c is not None]

    async def _try_enrich_jd_from_url(self, job_url: str) -> str | None:
        host = (urlparse(job_url).hostname or "").lower()
        for blocked in SKIP_ENRICH_HOSTS:
            if host == blocked or host.endswith(f".{blocked}"):
                return None
        try:
            _, html = await self.fetcher.get_text(job_url)
            text = html_to_clean_text(html, max_chars=12_000)
            if len(text) >= 200:
                return text
        except Exception as exc:
            logger.debug("Static JD enrich failed for %s: %s", job_url, exc)

        # Fallback: Layer 2B (agent-browser headless Chromium) -> Layer 2C (Jina Reader)
        try:
            return await self.web_discovery.fetch_rendered_text(job_url)
        except Exception as exc:
            logger.debug("Rendered JD enrich skipped for %s: %s", job_url, exc)
            return None


def _partition_pages_for_extraction(
    pages: list[DiscoveredPage],
    *,
    max_search_per_chunk: int = 10,
    max_search_chunks: int = 2,
) -> list[list[DiscoveredPage]]:
    """
    Split discovered pages into focused chunks (Careers/SPA vs Web Search snippets) so long
    career pages never truncate Tavily/Serper/Exa/SearXNG snippets out of the LLM prompt.
    """
    if not pages:
        return []

    career_pages = [p for p in pages if p.source_kind != "SEARCH_SNIPPET"]
    search_pages = [p for p in pages if p.source_kind == "SEARCH_SNIPPET"]

    total_chars = sum(len(p.text) for p in pages)
    if len(pages) <= 10 and total_chars <= 18_000 and not (career_pages and len(search_pages) >= 5):
        return [pages]

    chunks: list[list[DiscoveredPage]] = []
    if career_pages:
        chunks.append(career_pages)
    if search_pages:
        for i in range(0, len(search_pages), max_search_per_chunk):
            if len(chunks) >= (1 if career_pages else 0) + max_search_chunks:
                break
            chunks.append(search_pages[i : i + max_search_per_chunk])
    return chunks or [pages]


def _dedup_and_rank_raw_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate raw LLM job dicts by canonical URL, preferring FULL JDs and Remote/Hybrid."""
    by_url: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _score(item: dict[str, Any]) -> tuple[int, int, int]:
        wt = str(item.get("work_type") or "").strip().lower()
        wt_rank = 2 if wt == "remote" else (1 if wt == "hybrid" else 0)
        comp_rank = 1 if str(item.get("jd_completeness") or "").upper() == "FULL" else 0
        jd_len = len(str(item.get("job_description") or ""))
        return (wt_rank, comp_rank, jd_len)

    for item in items:
        raw_url = str(item.get("job_url") or "").strip()
        if not raw_url:
            continue
        key = canonicalize_url(raw_url)
        existing = by_url.get(key)
        if existing is None:
            by_url[key] = item
            order.append(key)
        elif _score(item) > _score(existing):
            by_url[key] = item

    deduped = [by_url[k] for k in order]
    deduped.sort(key=_score, reverse=True)
    return deduped


def parse_responses_jobs_payload(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract structured `jobs` array from an OpenAI Responses API JSON body."""
    text_candidates: list[str] = []
    if isinstance(body.get("output_text"), str) and body["output_text"].strip():
        text_candidates.append(body["output_text"].strip())

    for out_item in body.get("output") or []:
        if not isinstance(out_item, dict):
            continue
        for content in out_item.get("content") or []:
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                text_candidates.append(content["text"].strip())

    return _parse_jobs_from_text_candidates(text_candidates)


def parse_chat_completions_jobs_payload(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract structured `jobs` array from a VCodex / OpenAI Chat Completions JSON body."""
    text_candidates: list[str] = []
    for choice in body.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        msg = choice.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            text_candidates.append(msg["content"].strip())
    return _parse_jobs_from_text_candidates(text_candidates)


def _parse_jobs_from_text_candidates(text_candidates: list[str]) -> list[dict[str, Any]]:
    for raw in text_candidates:
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("jobs"), list):
            return [j for j in parsed["jobs"] if isinstance(j, dict)]
        if isinstance(parsed, list):
            return [j for j in parsed if isinstance(j, dict)]
    return []


def _url_matches_domain(url: str, canonical_domain: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host == canonical_domain or host.endswith(f".{canonical_domain}")


def _infer_source_label(url: str, canonical_domain: str | None) -> str:
    host = (urlparse(url).hostname or "").lower()
    if "greenhouse.io" in host:
        return "Greenhouse"
    if "lever.co" in host:
        return "Lever"
    if "ashbyhq.com" in host:
        return "Ashby"
    if "workable.com" in host:
        return "Workable"
    if "smartrecruiters.com" in host:
        return "SmartRecruiters"
    if "breezy.hr" in host:
        return "Breezy"
    if "recruitee.com" in host:
        return "Recruitee"
    if "pinpointhq.com" in host:
        return "Pinpoint"
    if "linkedin.com" in host:
        return "LinkedIn"
    if "indeed.com" in host:
        return "Indeed"
    if "wellfound.com" in host or "angel.co" in host:
        return "Wellfound"
    if "glassdoor.com" in host:
        return "Glassdoor"
    if "myworkdayjobs.com" in host:
        return "Workday"
    if canonical_domain and _url_matches_domain(url, canonical_domain):
        return "Company Careers"
    return "Web Search"


def _source_prefix(label: str) -> str:
    low = label.lower()
    if "greenhouse" in low:
        return "gh"
    if "lever" in low:
        return "lv"
    if "ashby" in low:
        return "ab"
    if "workable" in low:
        return "wk"
    if "smartrecruiters" in low:
        return "sr"
    if "breezy" in low:
        return "bz"
    if "recruitee" in low:
        return "rc"
    if "pinpoint" in low:
        return "pp"
    if "linkedin" in low:
        return "li"
    if "indeed" in low:
        return "in"
    if "career" in low:
        return "cr"
    return "ai"


def _parse_retry_after_seconds(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        secs = float(raw.strip())
        return max(0.2, min(secs, 15.0))
    except ValueError:
        return None


def _parse_date(val: Any) -> date | None:
    if not val:
        return None
    s = str(val).strip()
    if len(s) >= 10:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    return None
