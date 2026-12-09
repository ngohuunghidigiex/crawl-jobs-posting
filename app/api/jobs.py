import csv
import io
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_db_session
from app.models import CrawledJob, CrawlerCompany, CrawlerCompanyMapping
from app.schemas import CrawledJobItem, JobsPullResponse
from app.security import verify_api_key

router = APIRouter(
    prefix="/api/v1/jobs",
    tags=["Jobs"],
    dependencies=[Depends(verify_api_key)],
)

CONFIDENCE_ALLOWED = {
    "HIGH": ["HIGH"],
    "MEDIUM": ["HIGH", "MEDIUM"],
    "LOW": ["HIGH", "MEDIUM", "LOW"],
}

CSV_HEADERS = [
    "Job ID",
    "Company ID",
    "Company Name",
    "Job Title",
    "Job URL",
    "Location",
    "Work Type",
    "JD Source",
    "JD Checked",
    "Featured (Yes/No)",
    "Job Description",
]


def _parse_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    if not cursor or not cursor.strip():
        return None
    parts = cursor.strip().split("|", 1)
    if len(parts) != 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid cursor format (expected '<iso_timestamp>|<job_id>')",
        )
    try:
        ts = datetime.fromisoformat(parts[0].replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid cursor timestamp",
        ) from exc
    return ts, parts[1]


def _format_cursor(updated_at: datetime, job_id: str) -> str:
    ts = updated_at
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return f"{ts.astimezone(UTC).isoformat().replace('+00:00', 'Z')}|{job_id}"


async def _query_jobs(
    session: AsyncSession,
    settings: Settings,
    *,
    updated_since: datetime | None,
    cursor: str | None,
    company_ids: str | None,
    job_status: Literal["OPEN", "CLOSED", "ALL"],
    work_types: str | None,
    only_tech: bool,
    min_confidence: Literal["HIGH", "MEDIUM", "LOW"],
    limit: int,
) -> JobsPullResponse:
    parsed_cursor = _parse_cursor(cursor)

    requested_company_ids = [
        c.strip() for c in (company_ids or "").split(",") if c and c.strip()
    ]

    # Resolve mapping scope:
    # - When specific company_ids are requested, join those exact mappings.
    # - When pulling all jobs, join ONLY primary mappings (is_primary=True) to prevent duplicate rows
    #   for duplicate TalentX leads pointing to the same canonical company.
    mapping_conditions = []
    if requested_company_ids:
        mapping_conditions.append(
            or_(
                CrawlerCompanyMapping.company_id.in_(requested_company_ids),
                CrawlerCompanyMapping.apollo_account_id.in_(requested_company_ids),
                CrawlerCompanyMapping.apollo_organization_id.in_(requested_company_ids),
            )
        )
    else:
        mapping_conditions.append(CrawlerCompanyMapping.is_primary.is_(True))

    conditions = [*mapping_conditions]

    quality_conditions = []
    if only_tech:
        quality_conditions.append(CrawledJob.is_tech_role.is_(True))

    quality_conditions.append(
        CrawledJob.company_match_confidence.in_(CONFIDENCE_ALLOWED[min_confidence])
    )

    if work_types is None:
        allowed_wt = set(settings.allowed_work_type_set)
        if settings.include_unknown_work_type:
            allowed_wt.add("Unknown")
        quality_conditions.append(CrawledJob.work_type.in_(sorted(allowed_wt)))
    elif work_types.strip().upper() != "ALL":
        parsed_wt = [w.strip().capitalize() for w in work_types.split(",") if w.strip()]
        if parsed_wt:
            quality_conditions.append(CrawledJob.work_type.in_(parsed_wt))

    if job_status == "ALL":
        # Always emit CLOSED jobs even if their work_type/confidence/tech flags drifted outside the
        # active OPEN filters, so downstream TalentX never leaves previously exported jobs stuck OPEN.
        conditions.append(or_(CrawledJob.job_status == "CLOSED", and_(*quality_conditions)))
    elif job_status == "OPEN":
        conditions.append(CrawledJob.job_status == "OPEN")
        conditions.extend(quality_conditions)
    else:
        conditions.append(CrawledJob.job_status == "CLOSED")

    if updated_since is not None:
        since_dt = updated_since
        if since_dt.tzinfo is None:
            since_dt = since_dt.replace(tzinfo=UTC)
        conditions.append(CrawledJob.updated_at >= since_dt)

    if parsed_cursor is not None:
        cur_ts, cur_job_id = parsed_cursor
        conditions.append(
            or_(
                CrawledJob.updated_at > cur_ts,
                and_(CrawledJob.updated_at == cur_ts, CrawledJob.job_id > cur_job_id),
            )
        )

    stmt = (
        select(CrawledJob, CrawlerCompanyMapping, CrawlerCompany)
        .join(CrawlerCompany, CrawledJob.crawler_company_id == CrawlerCompany.id)
        .join(
            CrawlerCompanyMapping,
            CrawlerCompanyMapping.crawler_company_id == CrawlerCompany.id,
        )
        .where(*conditions)
        .order_by(CrawledJob.updated_at.asc(), CrawledJob.job_id.asc())
        .limit(limit + 1)
    )

    rows = list((await session.execute(stmt)).all())
    has_more = len(rows) > limit
    page_rows = rows[:limit]

    items: list[CrawledJobItem] = []
    for job, mapping, company in page_rows:
        updated_ts = job.updated_at
        if updated_ts.tzinfo is None:
            updated_ts = updated_ts.replace(tzinfo=UTC)
        first_seen_ts = job.first_seen_at
        if first_seen_ts.tzinfo is None:
            first_seen_ts = first_seen_ts.replace(tzinfo=UTC)
        items.append(
            CrawledJobItem(
                job_id=job.job_id,
                company_id=mapping.company_id,
                apollo_account_id=mapping.apollo_account_id,
                apollo_organization_id=mapping.apollo_organization_id,
                company_name=mapping.talentx_company_name or company.company_name,
                job_title=job.job_title,
                job_url=job.job_url,
                location=job.location,
                work_type=job.work_type,
                jd_source=job.jd_source,
                jd_checked=job.jd_checked,
                featured=job.featured,
                job_description=job.job_description,
                posted_date=job.posted_date,
                job_status=job.job_status,
                jd_completeness=job.jd_completeness,
                company_match_confidence=job.company_match_confidence,
                match_evidence=job.match_evidence,
                is_tech_role=job.is_tech_role,
                first_seen_at=first_seen_ts,
                updated_at=updated_ts,
            )
        )

    next_cursor = (
        _format_cursor(items[-1].updated_at, items[-1].job_id)
        if has_more and items
        else None
    )
    return JobsPullResponse(
        items=items,
        count=len(items),
        next_cursor=next_cursor,
        has_more=has_more,
    )


@router.get("", response_model=JobsPullResponse)
async def pull_jobs_endpoint(
    updated_since: datetime | None = Query(
        default=None, description="ISO-8601 UTC timestamp for incremental pull"
    ),
    cursor: str | None = Query(
        default=None, description="Opaque pagination cursor returned by previous page"
    ),
    company_ids: str | None = Query(
        default=None, description="Comma-separated TalentX company_ids or Apollo IDs"
    ),
    job_status: Literal["OPEN", "CLOSED", "ALL"] = Query(default="OPEN", alias="status"),
    work_types: str | None = Query(
        default=None,
        description="Comma-separated work types (default: ALLOWED_WORK_TYPES from env, e.g. Remote,Hybrid; pass ALL for any)",
    ),
    only_tech: bool = Query(default=True),
    min_confidence: Literal["HIGH", "MEDIUM", "LOW"] = Query(default="HIGH"),
    limit: int = Query(default=200, ge=1, le=500),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> JobsPullResponse:
    """Pull normalized, CSV-equivalent job postings ready to upsert into TalentX public_job."""
    return await _query_jobs(
        session,
        settings,
        updated_since=updated_since,
        cursor=cursor,
        company_ids=company_ids,
        job_status=job_status,
        work_types=work_types,
        only_tech=only_tech,
        min_confidence=min_confidence,
        limit=limit,
    )


@router.get("/export.csv")
async def export_jobs_csv_endpoint(
    updated_since: datetime | None = Query(default=None),
    company_ids: str | None = Query(default=None),
    job_status: Literal["OPEN", "CLOSED", "ALL"] = Query(default="OPEN", alias="status"),
    work_types: str | None = Query(default=None),
    only_tech: bool = Query(default=True),
    min_confidence: Literal["HIGH", "MEDIUM", "LOW"] = Query(default="HIGH"),
    limit: int = Query(default=2000, ge=1, le=2000),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> StreamingResponse:
    """Export crawled jobs as a CSV file 100% compatible with TalentX's existing Import Jobs CSV drawer."""
    resp = await _query_jobs(
        session,
        settings,
        updated_since=updated_since,
        cursor=None,
        company_ids=company_ids,
        job_status=job_status,
        work_types=work_types,
        only_tech=only_tech,
        min_confidence=min_confidence,
        limit=limit,
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADERS)
    for item in resp.items:
        # Prefer Apollo ID if present so file works directly with TalentX's existing CSV importer today
        csv_company_id = item.apollo_account_id or item.apollo_organization_id or item.company_id
        writer.writerow(
            [
                item.job_id,
                csv_company_id,
                item.company_name,
                item.job_title,
                item.job_url,
                item.location or "",
                item.work_type,
                item.jd_source,
                item.jd_checked.strftime("%d-%m-%Y"),
                "Yes" if item.featured else "No",
                item.job_description,
            ]
        )

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="talentx-crawled-jobs.csv"'},
    )
