import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.crawlers.types import RawJobCandidate
from app.models import CrawledJob, CrawlerCompany, new_uuid, utc_now
from app.normalization import (
    build_stable_job_id,
    canonicalize_url,
    compute_content_hash,
    jaccard_similarity,
    normalize_job_title,
)
from app.services.filter_service import FilterDecision

SIMILARITY_THRESHOLD = 0.80
TITLE_DEDUP_WINDOW_DAYS = 30
_LOCATION_FILLER_RE = re.compile(
    r"\b(remote|hybrid|onsite|on-site|in-office|in office|work from home|wfh|anywhere|worldwide|global|distributed)\b",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


@dataclass(slots=True)
class UpsertStats:
    imported: int = 0
    updated: int = 0
    skipped_dup: int = 0
    closed: int = 0


def _source_quality_score(crawl_method: str, jd_completeness: str, jd_len: int) -> tuple[int, int, int]:
    """Higher tuple wins during cross-platform duplicate merge: ATS FULL > Web FULL > ATS SNIPPET > Web SNIPPET."""
    completeness_rank = 2 if jd_completeness == "FULL" else 1
    method_rank = 2 if crawl_method == "ATS_API" else 1
    return (completeness_rank, method_rank, jd_len)


def _normalize_location(location: str | None) -> str:
    """Normalize concrete geographic location, stripping generic work-type words like 'Remote'."""
    if not location:
        return ""
    cleaned = _LOCATION_FILLER_RE.sub(" ", location.lower())
    cleaned = _NON_ALNUM_RE.sub(" ", cleaned).strip()
    return cleaned


def _locations_conflict(loc_a: str | None, loc_b: str | None) -> bool:
    """Return True when both jobs specify concrete geographic locations that clearly differ (e.g. London vs New York)."""
    na = _normalize_location(loc_a)
    nb = _normalize_location(loc_b)
    if not na or not nb:
        return False
    if na == nb or na in nb or nb in na:
        return False
    return True


def _extract_boilerplate_lines(existing_rows: list[CrawledJob]) -> set[str]:
    """Identify normalized JD lines repeated across >50% of a company's jobs (e.g. EEO/company intro templates)."""
    jds = [r.job_description for r in existing_rows if r.job_description]
    if len(jds) < 2:
        return set()
    line_doc_counts: Counter[str] = Counter()
    for jd in jds:
        unique_lines = {
            line.strip().lower()
            for line in jd.splitlines()
            if len(line.strip()) >= 20
        }
        for line in unique_lines:
            line_doc_counts[line] += 1
    threshold = len(jds) / 2.0
    return {line for line, count in line_doc_counts.items() if count > threshold}


def _strip_boilerplate(text: str | None, boilerplate: set[str]) -> str:
    if not text:
        return ""
    if not boilerplate:
        return text
    kept = [
        line
        for line in text.splitlines()
        if line.strip().lower() not in boilerplate
    ]
    return "\n".join(kept).strip()


async def upsert_company_jobs(
    session: AsyncSession,
    company: CrawlerCompany,
    candidates: list[tuple[RawJobCandidate, FilterDecision]],
    settings: Settings,
    *,
    close_missing: bool = False,
) -> UpsertStats:
    """
    Persist deduplicated jobs for one canonical CrawlerCompany using 3-tier cross-platform dedup:
      Tier 1: Exact `external_native_id` OR `canonical_url`
      Tier 2: Cross-source exact `normalized_title` (within 30 days) with compatible work_type & non-conflicting location
      Tier 3: Boilerplate-stripped JD Jaccard similarity >= 0.80 among OPEN jobs (never across conflicting native IDs/locations)

    When duplicates collide across platforms (e.g. Greenhouse + LinkedIn), the existing stable
    `job_id` is preserved and richer JD content upgrades the stored record cleanly.
    """
    stats = UpsertStats()
    now = utc_now()
    today = date.today()
    company_key = company.canonical_domain or company.linkedin_slug or company.id

    existing_rows = list(
        (
            await session.execute(
                select(CrawledJob).where(CrawledJob.crawler_company_id == company.id)
            )
        )
        .scalars()
        .all()
    )
    boilerplate_lines = _extract_boilerplate_lines(existing_rows)

    seen_existing_ids: set[str] = set()
    imported_this_run = 0

    for candidate, decision in candidates:
        norm_title = normalize_job_title(candidate.job_title)
        canon_url = canonicalize_url(candidate.job_url)
        c_hash = compute_content_hash(candidate.job_title, candidate.job_description)

        matched = _find_duplicate(
            existing_rows,
            native_id=candidate.external_native_id,
            canonical_url=canon_url,
            normalized_title=norm_title,
            work_type=decision.work_type,
            location=candidate.location,
            crawl_method=candidate.crawl_method,
            jd_source=candidate.jd_source,
            description=candidate.job_description,
            boilerplate_lines=boilerplate_lines,
            now=now,
        )

        if matched is not None:
            seen_existing_ids.add(matched.id)
            changed = _merge_into_existing(matched, candidate, decision, canon_url, c_hash, today, now)
            if changed:
                stats.updated += 1
            else:
                stats.skipped_dup += 1
            continue

        # Skip only new inserts past max_jobs_per_company; keep iterating so existing open jobs
        # appearing later in the listing are still matched and not falsely counted as missing.
        if imported_this_run >= settings.max_jobs_per_company:
            continue

        job_id = build_stable_job_id(
            candidate.source_prefix,
            company_key,
            candidate.external_native_id or canon_url or f"{norm_title}|{decision.work_type}",
        )
        # Ensure global uniqueness even on hash edge cases
        if any(r.job_id == job_id for r in existing_rows):
            stats.skipped_dup += 1
            continue

        new_row = CrawledJob(
            id=new_uuid(),
            job_id=job_id,
            crawler_company_id=company.id,
            job_title=candidate.job_title[:255],
            normalized_title=norm_title[:255],
            job_url=candidate.job_url[:1000],
            canonical_url=canon_url[:1000],
            location=candidate.location[:255] if candidate.location else None,
            work_type=decision.work_type,
            jd_source=candidate.jd_source[:100],
            jd_checked=today,
            posted_date=candidate.posted_date,
            featured=decision.featured,
            job_description=candidate.job_description,
            external_native_id=candidate.external_native_id[:128] if candidate.external_native_id else None,
            crawl_method=candidate.crawl_method,
            jd_completeness=candidate.jd_completeness,
            content_hash=c_hash,
            is_tech_role=decision.is_tech_role,
            company_match_confidence=candidate.company_match_confidence,
            match_evidence=candidate.match_evidence,
            job_status="OPEN",
            missed_crawl_count=0,
            first_seen_at=now,
            last_seen_at=now,
            updated_at=now,
        )
        session.add(new_row)
        existing_rows.append(new_row)
        seen_existing_ids.add(new_row.id)
        imported_this_run += 1
        stats.imported += 1

    # Auto-close stale OPEN jobs missing across >= stale_miss_threshold consecutive successful crawls
    if close_missing:
        for row in existing_rows:
            if row.job_status != "OPEN" or row.id in seen_existing_ids:
                continue
            row.missed_crawl_count += 1
            if row.missed_crawl_count >= settings.stale_miss_threshold:
                row.job_status = "CLOSED"
                row.updated_at = now
                stats.closed += 1

    await session.flush()
    return stats


async def close_stale_unseen_jobs(
    session: AsyncSession,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> int:
    """Close OPEN jobs not seen within `stale_job_max_unseen_days` (default 14 days) and bump updated_at."""
    ref = now or utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    cutoff = ref - timedelta(days=settings.stale_job_max_unseen_days)

    rows = list(
        (
            await session.execute(
                select(CrawledJob).where(
                    CrawledJob.job_status == "OPEN",
                    CrawledJob.last_seen_at < cutoff,
                )
            )
        )
        .scalars()
        .all()
    )
    closed = 0
    for row in rows:
        row.job_status = "CLOSED"
        row.updated_at = ref
        closed += 1

    if closed:
        await session.commit()
    return closed


def _find_duplicate(
    existing_rows: list[CrawledJob],
    *,
    native_id: str | None,
    canonical_url: str,
    normalized_title: str,
    work_type: str,
    location: str | None,
    crawl_method: str,
    jd_source: str,
    description: str,
    boilerplate_lines: set[str],
    now: datetime,
) -> CrawledJob | None:
    # Tier 1: Exact native ATS ID or canonical URL
    for row in existing_rows:
        if native_id and row.external_native_id and row.external_native_id == native_id:
            return row
        if canonical_url and row.canonical_url == canonical_url:
            return row

    # Tier 2: Cross-source normalized title match within 30 days with compatible work_type and location
    cutoff = now - timedelta(days=TITLE_DEDUP_WINDOW_DAYS)
    for row in existing_rows:
        # Distinct native ATS IDs are guaranteed separate postings (e.g. London vs New York)
        if native_id and row.external_native_id and row.external_native_id != native_id:
            continue
        # Only collapse by title across DIFFERENT sources (e.g. ATS vs Career Page / Job Board)
        same_source = (row.crawl_method == crawl_method) and (
            (row.jd_source or "").lower() == (jd_source or "").lower()
        )
        if same_source:
            continue
        row_seen = row.last_seen_at
        if row_seen.tzinfo is None:
            row_seen = row_seen.replace(tzinfo=UTC)
        if row_seen < cutoff:
            continue
        if normalized_title and row.normalized_title == normalized_title:
            if _locations_conflict(row.location, location):
                continue
            if (
                row.work_type == work_type
                or row.work_type == "Unknown"
                or work_type == "Unknown"
            ):
                return row

    # Tier 3: Cross-source boilerplate-stripped JD text similarity (>= 0.80) among OPEN jobs
    cleaned_cand_desc = _strip_boilerplate(description, boilerplate_lines)
    if len(cleaned_cand_desc) >= 150:
        for row in existing_rows:
            if row.job_status != "OPEN":
                continue
            if native_id and row.external_native_id and row.external_native_id != native_id:
                continue
            same_source = (row.crawl_method == crawl_method) and (
                (row.jd_source or "").lower() == (jd_source or "").lower()
            )
            if same_source:
                continue
            if _locations_conflict(row.location, location):
                continue
            cleaned_row_desc = _strip_boilerplate(row.job_description, boilerplate_lines)
            if len(cleaned_row_desc) < 150:
                continue
            if jaccard_similarity(cleaned_row_desc, cleaned_cand_desc) >= SIMILARITY_THRESHOLD:
                return row

    return None


def _merge_into_existing(
    existing: CrawledJob,
    candidate: RawJobCandidate,
    decision: FilterDecision,
    canonical_url: str,
    content_hash: str,
    today: date,
    now: datetime,
) -> bool:
    """Update existing job record in place when incoming duplicate is fresher or higher quality.

    Bookkeeping fields (last_seen_at, jd_checked, missed_crawl_count) do NOT bump updated_at.
    """
    changed = False
    existing.last_seen_at = now
    existing.jd_checked = today
    existing.missed_crawl_count = 0

    if existing.job_status == "CLOSED":
        existing.job_status = "OPEN"
        changed = True

    old_rank = _source_quality_score(
        existing.crawl_method, existing.jd_completeness, len(existing.job_description or "")
    )
    new_rank = _source_quality_score(
        candidate.crawl_method, candidate.jd_completeness, len(candidate.job_description or "")
    )

    if new_rank > old_rank:
        existing.job_description = candidate.job_description
        existing.jd_completeness = candidate.jd_completeness
        existing.jd_source = candidate.jd_source[:100]
        existing.crawl_method = candidate.crawl_method
        existing.job_url = candidate.job_url[:1000]
        existing.canonical_url = canonical_url[:1000]
        existing.content_hash = content_hash
        if candidate.external_native_id and not existing.external_native_id:
            existing.external_native_id = candidate.external_native_id[:128]
        changed = True

    if existing.work_type == "Unknown" and decision.work_type != "Unknown":
        existing.work_type = decision.work_type
        changed = True

    if not existing.location and candidate.location:
        existing.location = candidate.location[:255]
        changed = True

    if not existing.posted_date and candidate.posted_date:
        existing.posted_date = candidate.posted_date
        changed = True

    if decision.featured and not existing.featured:
        existing.featured = True
        changed = True

    if changed:
        existing.updated_at = now

    return changed
