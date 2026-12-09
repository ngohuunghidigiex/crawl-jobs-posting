import logging
import re
from datetime import UTC, date, datetime
from typing import Any

import httpx

from app.crawlers.safe_fetcher import SafeHttpFetcher, html_to_clean_text
from app.crawlers.types import AtsDetectionResult, RawJobCandidate
from app.normalization import normalize_work_type

logger = logging.getLogger(__name__)

# Patterns linking company career pages to public ATS boards
ATS_URL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("GREENHOUSE", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([a-zA-Z0-9_-]+)", re.IGNORECASE)),
    ("LEVER", re.compile(r"jobs\.(?:eu\.)?lever\.co/([a-zA-Z0-9_.-]+)", re.IGNORECASE)),
    ("ASHBY", re.compile(r"jobs\.ashbyhq\.com/([a-zA-Z0-9_.-]+)", re.IGNORECASE)),
    ("WORKABLE", re.compile(r"apply\.workable\.com/([a-zA-Z0-9_.-]+)", re.IGNORECASE)),
    ("SMARTRECRUITERS", re.compile(r"jobs\.smartrecruiters\.com/([a-zA-Z0-9_.-]+)", re.IGNORECASE)),
    ("BREEZY", re.compile(r"https?://([a-zA-Z0-9_-]+)\.breezy\.hr\b", re.IGNORECASE)),
    ("RECRUITEE", re.compile(r"https?://([a-zA-Z0-9_-]+)\.recruitee\.com\b", re.IGNORECASE)),
    ("PINPOINT", re.compile(r"https?://([a-zA-Z0-9_-]+)\.pinpointhq\.com\b", re.IGNORECASE)),
]

CAREER_PATHS = ("/careers", "/jobs", "/")


class DirectAtsClient:
    """
    Layer 1 ($0 cost) direct JSON API connectors for 8 public ATS boards:
    - Greenhouse (`boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true`)
    - Lever (`api.lever.co/v0/postings/{slug}?mode=json`)
    - Ashby (`api.ashbyhq.com/posting-api/job-board/{slug}`)
    - Workable (`apply.workable.com/api/v1/widget/accounts/{slug}`)
    - SmartRecruiters (`api.smartrecruiters.com/v1/companies/{slug}/postings`)
    - Breezy HR (`{slug}.breezy.hr/json`)
    - Recruitee (`{slug}.recruitee.com/api/offers/`)
    - Pinpoint (`{slug}.pinpointhq.com/postings.json`)
    """

    def __init__(self, fetcher: SafeHttpFetcher) -> None:
        self.fetcher = fetcher

    async def detect_ats(
        self, canonical_domain: str | None, website: str | None = None
    ) -> AtsDetectionResult | None:
        """Probe company website URL, /careers, /jobs, jobs.* subdomains, and homepage HTML to detect public ATS boards."""
        # Direct match when company.website itself points to a hosted ATS board (e.g. https://acme.breezy.hr)
        direct = detect_ats_from_text(website)
        if direct is not None:
            return direct

        if not canonical_domain:
            return None

        probe_urls = [f"https://{canonical_domain}{path}" for path in CAREER_PATHS]
        probe_urls.extend(
            [
                f"https://jobs.{canonical_domain}",
                f"https://careers.{canonical_domain}",
            ]
        )

        for url in probe_urls:
            try:
                final_url, html = await self.fetcher.get_text(url)
            except Exception as exc:
                logger.debug("ATS probe skipped for %s: %s", url, exc)
                continue

            # Check both redirected final URL and page HTML
            detected = detect_ats_from_text(final_url) or detect_ats_from_text(html)
            if detected is not None:
                return detected

        # Lightweight slug probe on Greenhouse & Lever using domain root (e.g. stripe.com -> stripe)
        root_slug = canonical_domain.split(".")[0].strip().lower()
        if len(root_slug) >= 3:
            for provider, probe_url in (
                ("GREENHOUSE", f"https://boards-api.greenhouse.io/v1/boards/{root_slug}/jobs"),
                ("LEVER", f"https://api.lever.co/v0/postings/{root_slug}?mode=json"),
                ("ASHBY", f"https://api.ashbyhq.com/posting-api/job-board/{root_slug}"),
            ):
                try:
                    _, payload = await self.fetcher.get_json(probe_url)
                    if _ats_payload_belongs_to_domain(provider, payload, canonical_domain):
                        return AtsDetectionResult(provider=provider, slug=root_slug)
                except Exception:
                    continue

        return None

    async def fetch_jobs(
        self, provider: str, slug: str, canonical_domain: str | None = None
    ) -> list[RawJobCandidate]:
        provider_upper = provider.upper()
        if provider_upper == "GREENHOUSE":
            return await self._fetch_greenhouse(slug, canonical_domain)
        if provider_upper == "LEVER":
            return await self._fetch_lever(slug, canonical_domain)
        if provider_upper == "ASHBY":
            return await self._fetch_ashby(slug, canonical_domain)
        if provider_upper == "WORKABLE":
            return await self._fetch_workable(slug, canonical_domain)
        if provider_upper == "SMARTRECRUITERS":
            return await self._fetch_smartrecruiters(slug, canonical_domain)
        if provider_upper == "BREEZY":
            return await self._fetch_breezy(slug, canonical_domain)
        if provider_upper == "RECRUITEE":
            return await self._fetch_recruitee(slug, canonical_domain)
        if provider_upper == "PINPOINT":
            return await self._fetch_pinpoint(slug, canonical_domain)
        return []

    async def _fetch_greenhouse(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, dict):
            return []
        jobs = data.get("jobs") or []
        results: list[RawJobCandidate] = []
        for item in jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            job_url = str(item.get("absolute_url") or "").strip()
            if not title or not job_url:
                continue
            loc_obj = item.get("location")
            location = str(loc_obj.get("name") or "").strip() if isinstance(loc_obj, dict) else None
            content_html = str(item.get("content") or "")
            jd_text = html_to_clean_text(content_html)
            posted = _parse_iso_date(item.get("first_published") or item.get("updated_at"))
            work_type = normalize_work_type(None, location=location, title=title, jd_text=jd_text)
            native_id = f"gh:{slug}:{item.get('id')}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Greenhouse",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Greenhouse board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="gh",
                )
            )
        return results

    async def _fetch_lever(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, list):
            return []
        results: list[RawJobCandidate] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            title = str(item.get("text") or "").strip()
            job_url = str(item.get("hostedUrl") or item.get("applyUrl") or "").strip()
            if not title or not job_url:
                continue
            cats = item.get("categories") if isinstance(item.get("categories"), dict) else {}
            location = str(cats.get("location") or "").strip() or None
            workplace = str(item.get("workplaceType") or "").strip() or None

            parts: list[str] = []
            if item.get("descriptionPlain"):
                parts.append(str(item["descriptionPlain"]).strip())
            elif item.get("description"):
                parts.append(html_to_clean_text(str(item["description"])))
            for lst in item.get("lists") or []:
                if isinstance(lst, dict):
                    heading = str(lst.get("text") or "").strip()
                    content = html_to_clean_text(str(lst.get("content") or ""))
                    if heading and content:
                        parts.append(f"{heading}\n{content}")
            if item.get("additionalPlain"):
                parts.append(str(item["additionalPlain"]).strip())
            jd_text = "\n\n".join(p for p in parts if p).strip()

            posted = _parse_epoch_ms_date(item.get("createdAt"))
            work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
            native_id = f"lv:{slug}:{item.get('id')}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Lever",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Lever board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="lv",
                )
            )
        return results

    async def _fetch_ashby(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, dict):
            return []
        jobs = data.get("jobs") or []
        results: list[RawJobCandidate] = []
        for item in jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            job_url = str(item.get("jobUrl") or item.get("applyUrl") or "").strip()
            if not title or not job_url:
                continue
            location = str(item.get("location") or "").strip() or None
            is_remote = item.get("isRemote")
            workplace = str(item.get("workplaceType") or ("Remote" if is_remote else "")).strip() or None
            jd_text = str(item.get("descriptionPlain") or "").strip()
            if not jd_text and item.get("descriptionHtml"):
                jd_text = html_to_clean_text(str(item["descriptionHtml"]))
            posted = _parse_iso_date(item.get("publishedAt"))
            work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
            native_id = f"ab:{slug}:{item.get('id') or job_url}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Ashby",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Ashby board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="ab",
                )
            )
        return results

    async def _fetch_workable(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, dict):
            return []
        jobs = data.get("jobs") or []
        results: list[RawJobCandidate] = []
        for item in jobs:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            job_url = str(item.get("url") or "").strip()
            if not title or not job_url:
                continue
            loc_parts = [str(item.get(k) or "").strip() for k in ("city", "state", "country")]
            location = ", ".join(p for p in loc_parts if p) or None
            workplace = "Remote" if item.get("telecommuting") else None
            jd_text = html_to_clean_text(str(item.get("description") or ""))
            posted = _parse_iso_date(item.get("published_on"))
            work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
            native_id = f"wk:{slug}:{item.get('shortcode') or job_url}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Workable",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Workable board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="wk",
                )
            )
        return results

    async def _fetch_smartrecruiters(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=50"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, dict):
            return []
        postings = data.get("content") or []
        results: list[RawJobCandidate] = []
        for item in postings:
            if not isinstance(item, dict):
                continue
            title = str(item.get("name") or "").strip()
            posting_id = str(item.get("id") or "").strip()
            if not title or not posting_id:
                continue
            job_url = f"https://jobs.smartrecruiters.com/{slug}/{posting_id}"
            loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
            loc_parts = [str(loc_obj.get(k) or "").strip() for k in ("city", "region", "country")]
            location = ", ".join(p for p in loc_parts if p) or None
            workplace = "Remote" if loc_obj.get("remote") else ("Hybrid" if loc_obj.get("hybrid") else None)
            posted = _parse_iso_date(item.get("releasedDate"))

            # Fetch detailed posting text for full JD when available
            jd_text = ""
            try:
                _, detail = await self.fetcher.get_json(
                    f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{posting_id}"
                )
                if isinstance(detail, dict):
                    job_ad = detail.get("jobAd") or {}
                    sections = job_ad.get("sections") if isinstance(job_ad, dict) else {}
                    if isinstance(sections, dict):
                        parts = [
                            html_to_clean_text(str(sec.get("text") or ""))
                            for sec in sections.values()
                            if isinstance(sec, dict) and sec.get("text")
                        ]
                        jd_text = "\n\n".join(p for p in parts if p)
            except httpx.HTTPError:
                pass

            work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
            native_id = f"sr:{slug}:{posting_id}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="SmartRecruiters",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct SmartRecruiters board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="sr",
                )
            )
        return results

    async def _fetch_breezy(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://{slug}.breezy.hr/json"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, list):
            return []
        results: list[RawJobCandidate] = []
        detail_fetches = 0
        for item in data:
            if not isinstance(item, dict):
                continue
            title = str(item.get("name") or "").strip()
            job_url = str(item.get("url") or "").strip()
            if not title or not job_url:
                continue
            loc_obj = item.get("location") if isinstance(item.get("location"), dict) else {}
            location = str(loc_obj.get("name") or "").strip() or None
            is_remote = loc_obj.get("is_remote")
            dept = str(item.get("department") or "").strip() or None
            emp_type = (
                str(item["type"].get("name") or "").strip()
                if isinstance(item.get("type"), dict)
                else None
            )

            if is_remote is True:
                workplace: str | None = "Remote"
            elif is_remote is False and not re.search(
                r"\b(remote|hybrid|distributed|work\s+from\s+home)\b",
                f"{title} {location or ''}",
                re.IGNORECASE,
            ):
                workplace = "On-site"
            else:
                workplace = None

            work_type = normalize_work_type(workplace, location=location, title=title)
            jd_text = ""
            # Only fetch full Breezy HTML job pages for Remote/Hybrid/Unknown candidates (capped at 15)
            if work_type in {"Remote", "Hybrid", "Unknown"} and detail_fetches < 15:
                try:
                    _, html = await self.fetcher.get_text(job_url)
                    jd_text = html_to_clean_text(html)
                    detail_fetches += 1
                    work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
                except Exception:
                    pass

            if not jd_text:
                summary_parts = [p for p in (title, location, emp_type, dept) if p]
                jd_text = " | ".join(summary_parts)

            posted = _parse_iso_date(item.get("published_date"))
            native_id = f"bz:{slug}:{item.get('id') or item.get('friendly_id') or job_url}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Breezy",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Breezy board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="bz",
                )
            )
        return results

    async def _fetch_recruitee(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://{slug}.recruitee.com/api/offers/"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, dict):
            return []
        offers = data.get("offers") or []
        results: list[RawJobCandidate] = []
        for item in offers:
            if not isinstance(item, dict):
                continue
            status = str(item.get("status") or "published").lower()
            if status not in {"published", "open", ""}:
                continue
            title = str(item.get("title") or "").strip()
            job_url = str(item.get("careers_url") or "").strip()
            if not title or not job_url:
                continue
            location = str(item.get("location") or "").strip() or None
            if item.get("remote"):
                workplace: str | None = "Remote"
            elif item.get("hybrid"):
                workplace = "Hybrid"
            elif item.get("on_site"):
                workplace = "Onsite"
            else:
                workplace = None

            parts = [
                html_to_clean_text(str(item.get("description") or "")),
                html_to_clean_text(str(item.get("requirements") or "")),
            ]
            jd_text = "\n\n".join(p for p in parts if p).strip()
            posted = _parse_iso_date(item.get("published_at") or item.get("created_at"))
            work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
            native_id = f"rc:{slug}:{item.get('id') or item.get('slug') or job_url}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Recruitee",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Recruitee board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="rc",
                )
            )
        return results

    async def _fetch_pinpoint(self, slug: str, domain: str | None) -> list[RawJobCandidate]:
        url = f"https://{slug}.pinpointhq.com/postings.json"
        _, data = await self.fetcher.get_json(url)
        if not isinstance(data, dict):
            return []
        postings = data.get("data") or []
        results: list[RawJobCandidate] = []
        for item in postings:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            job_url = str(item.get("url") or "").strip()
            if not title or not job_url:
                continue
            loc_obj = item.get("location")
            location = (
                str(loc_obj.get("name") or "").strip() or None
                if isinstance(loc_obj, dict)
                else (str(loc_obj).strip() or None if loc_obj else None)
            )
            workplace = str(item.get("workplace_type") or item.get("workplace_type_text") or "").strip() or None
            parts = [
                html_to_clean_text(str(item.get("description") or "")),
                html_to_clean_text(str(item.get("key_responsibilities") or "")),
                html_to_clean_text(str(item.get("skills_knowledge_expertise") or "")),
            ]
            jd_text = "\n\n".join(p for p in parts if p).strip()
            posted = _parse_iso_date(item.get("created_at") or item.get("updated_at"))
            work_type = normalize_work_type(workplace, location=location, title=title, jd_text=jd_text)
            native_id = f"pp:{slug}:{item.get('id') or job_url}"
            results.append(
                RawJobCandidate(
                    job_title=title[:255],
                    job_url=job_url[:1000],
                    jd_source="Pinpoint",
                    crawl_method="ATS_API",
                    job_description=jd_text or title,
                    location=location[:255] if location else None,
                    work_type=work_type,
                    posted_date=posted,
                    external_native_id=native_id,
                    jd_completeness="FULL" if len(jd_text) >= 120 else "SNIPPET",
                    company_match_confidence="HIGH",
                    match_evidence=f"Direct Pinpoint board '{slug}'" + (f" ({domain})" if domain else ""),
                    source_prefix="pp",
                )
            )
        return results


def detect_ats_from_text(text: str | None) -> AtsDetectionResult | None:
    if not text:
        return None
    for provider, pattern in ATS_URL_PATTERNS:
        match = pattern.search(text)
        if match:
            slug = match.group(1).strip().strip("/")
            if slug and slug.lower() not in {"embed", "jobs", "api", "v1"}:
                return AtsDetectionResult(provider=provider, slug=slug)
    return None


def _ats_payload_belongs_to_domain(provider: str, payload: Any, canonical_domain: str) -> bool:
    """Guard slug-guessing against colliding with an unrelated company using the same root slug."""
    domain_lower = canonical_domain.lower()
    if provider == "GREENHOUSE" and isinstance(payload, dict):
        jobs = payload.get("jobs")
        if not isinstance(jobs, list) or not jobs:
            return False
        # Require explicit domain mention in at least one job URL/content or metadata
        blob = str(payload)[:12000].lower()
        return domain_lower in blob
    if provider == "LEVER" and isinstance(payload, list) and payload:
        blob = str(payload[:5])[:12000].lower()
        return domain_lower in blob
    if provider == "ASHBY" and isinstance(payload, dict):
        jobs = payload.get("jobs")
        if not isinstance(jobs, list) or not jobs:
            return False
        blob = str(payload)[:12000].lower()
        return domain_lower in blob
    return False


def _parse_iso_date(val: Any) -> date | None:
    if not val:
        return None
    s = str(val).strip()
    if len(s) >= 10:
        try:
            return date.fromisoformat(s[:10])
        except ValueError:
            return None
    return None


def _parse_epoch_ms_date(val: Any) -> date | None:
    if not isinstance(val, (int, float)) or val <= 0:
        return None
    try:
        return datetime.fromtimestamp(val / 1000.0, tz=UTC).date()
    except (ValueError, OSError):
        return None
