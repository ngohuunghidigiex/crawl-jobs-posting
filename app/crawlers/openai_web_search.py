import json
import logging
import re
from datetime import date
from typing import Any
from urllib.parse import urlparse

import httpx

from app.config import Settings, get_settings
from app.crawlers.safe_fetcher import SafeHttpFetcher, html_to_clean_text
from app.crawlers.types import RawJobCandidate
from app.normalization import normalize_work_type
from app.security import SsrfBlockedError, validate_url_syntax

logger = logging.getLogger(__name__)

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

SYSTEM_PROMPT = """You are a precise B2B job-posting research engine for TalentX.
Your task is to find currently OPEN job postings for ONE specific company across its official careers site, ATS boards (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Workday, Breezy), and public job boards (LinkedIn, Indeed, Wellfound, Glassdoor).

STRICT RULES:
1. ENTITY ACCURACY FIRST: Only include jobs that belong to the EXACT target company identified by the provided website domain and/or LinkedIn company URL. Do NOT confuse similarly named companies.
   - Set company_match_confidence = "HIGH" ONLY when the posting URL is on the company's own domain, linked from its official careers/ATS page, or clearly matches its LinkedIn company slug/domain.
   - Otherwise set "MEDIUM" or "LOW" and explain why in match_evidence.
2. ZERO HALLUCINATION:
   - Every job MUST have a real https:// job_url found via web_search. Never fabricate or guess URLs.
   - Do NOT invent job responsibilities or requirements. If you can read the full posting text, copy/clean it accurately and set jd_completeness = "FULL". If only a search snippet is accessible (e.g., behind LinkedIn login), keep only verified facts from the snippet and set jd_completeness = "SNIPPET".
3. FOCUS & FRESHNESS:
   - Prioritize Engineering, AI/ML, Data, QA/Test Automation, DevOps/Cloud, Security, Mobile, Product, and Technical Leadership roles.
   - Prioritize Remote and Hybrid positions (still label work_type honestly: Remote, Hybrid, Onsite, or Unknown).
   - Skip clearly closed or expired postings; provide posted_date in YYYY-MM-DD format if visible, otherwise null.
   - Deduplicate identical roles if found on multiple boards, preferring the official company careers / ATS URL and fuller JD.
"""


class OpenAiWebSearchProvider:
    """Layer 2 multi-platform job discovery via OpenAI Responses API `web_search` tool."""

    def __init__(
        self,
        settings: Settings | None = None,
        fetcher: SafeHttpFetcher | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.fetcher = fetcher or SafeHttpFetcher(self.settings)
        self.transport = transport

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
    ) -> list[RawJobCandidate]:
        if not self.is_configured:
            logger.info("OpenAI web_search skipped: OPENAI_API_KEY not configured or disabled")
            return []

        cap = max_jobs or self.settings.max_jobs_per_company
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
            "Search the company's careers page, ATS boards, and major job boards. "
            "Return strictly valid JSON matching the schema. If no open matching jobs are found, return {\"jobs\": []}."
        )

        payload = {
            "model": self.settings.openai_model,
            "tools": [{"type": "web_search"}],
            "input": [
                {"role": "system", "content": SYSTEM_PROMPT},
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

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(self.settings.openai_timeout_seconds),
            transport=self.transport,
        ) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            resp.raise_for_status()
            body = resp.json()

        raw_items = parse_responses_jobs_payload(body)
        candidates: list[RawJobCandidate] = []
        for item in raw_items[:cap]:
            title = str(item.get("job_title") or "").strip()
            job_url = str(item.get("job_url") or "").strip()
            if not title or not job_url:
                continue
            try:
                job_url = validate_url_syntax(job_url)
            except SsrfBlockedError:
                logger.debug("Skipping invalid/non-https job URL from AI: %s", job_url)
                continue

            jd_text = str(item.get("job_description") or "").strip()
            completeness = str(item.get("jd_completeness") or "SNIPPET").upper()
            if completeness not in {"FULL", "SNIPPET"}:
                completeness = "FULL" if len(jd_text) >= 400 else "SNIPPET"

            # Best-effort direct fetch to upgrade snippet JDs into full verified text on open pages
            if completeness == "SNIPPET" or len(jd_text) < 350:
                enriched = await self._try_enrich_jd_from_url(job_url)
                if enriched and len(enriched) > len(jd_text) + 120:
                    jd_text = enriched
                    completeness = "FULL"

            source_label = str(item.get("jd_source") or _infer_source_label(job_url, canonical_domain)).strip()
            if completeness == "SNIPPET" and "(snippet)" not in source_label.lower():
                source_label = f"{source_label} (Snippet)"

            confidence = str(item.get("company_match_confidence") or "LOW").upper()
            if confidence not in {"HIGH", "MEDIUM", "LOW"}:
                confidence = "LOW"
            # Upgrade confidence if URL is directly on the company's own canonical domain
            if canonical_domain and _url_matches_domain(job_url, canonical_domain):
                confidence = "HIGH"

            location = str(item.get("location") or "").strip() or None
            work_type = normalize_work_type(
                item.get("work_type"), location=location, title=title, jd_text=jd_text
            )
            posted = _parse_date(item.get("posted_date"))
            evidence = str(item.get("match_evidence") or "").strip() or None

            candidates.append(
                RawJobCandidate(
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
            )
        return candidates

    async def _try_enrich_jd_from_url(self, job_url: str) -> str | None:
        host = (urlparse(job_url).hostname or "").lower()
        for blocked in SKIP_ENRICH_HOSTS:
            if host == blocked or host.endswith(f".{blocked}"):
                return None
        try:
            _, html = await self.fetcher.get_text(job_url)
            text = html_to_clean_text(html, max_chars=12_000)
            return text if len(text) >= 200 else None
        except Exception as exc:
            logger.debug("Optional JD enrich skipped for %s: %s", job_url, exc)
            return None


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
    if "linkedin" in low:
        return "li"
    if "indeed" in low:
        return "in"
    if "career" in low:
        return "cr"
    return "ai"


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
