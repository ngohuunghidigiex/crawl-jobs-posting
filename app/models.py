import uuid
from datetime import UTC, date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_uuid() -> str:
    return str(uuid.uuid4())


class CrawlerCompany(Base):
    """Canonical company entity deduplicated by domain, LinkedIn slug, or external company_id."""

    __tablename__ = "crawler_company"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    website: Mapped[str | None] = mapped_column(String(500), nullable=True)
    canonical_domain: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    linkedin_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    linkedin_slug: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)

    # Cached Direct ATS detection (GREENHOUSE | LEVER | ASHBY | WORKABLE | SMARTRECRUITERS | NONE)
    ats_provider: Mapped[str | None] = mapped_column(String(40), nullable=True)
    ats_slug: Mapped[str | None] = mapped_column(String(128), nullable=True)
    ats_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    last_crawled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_crawl_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    last_crawl_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    mappings: Mapped[list["CrawlerCompanyMapping"]] = relationship(
        back_populates="crawler_company", cascade="all, delete-orphan"
    )
    jobs: Mapped[list["CrawledJob"]] = relationship(
        back_populates="crawler_company", cascade="all, delete-orphan"
    )


class CrawlerCompanyMapping(Base):
    """Maps each TalentX company_id (sales_lead.id / Apollo IDs) to one deduplicated CrawlerCompany."""

    __tablename__ = "crawler_company_mapping"

    company_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    crawler_company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("crawler_company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    apollo_account_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    apollo_organization_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    talentx_company_name: Mapped[str] = mapped_column(String(255), nullable=False)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    crawler_company: Mapped[CrawlerCompany] = relationship(back_populates="mappings")


class CrawledJob(Base):
    """Normalized job posting matching TalentX PublicJob / CSV import columns 1-to-1."""

    __tablename__ = "crawled_job"
    __table_args__ = (
        Index("idx_crawled_job_company_status", "crawler_company_id", "job_status"),
        Index("idx_crawled_job_updated_id", "updated_at", "job_id"),
        Index("idx_crawled_job_company_norm_title", "crawler_company_id", "normalized_title"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    crawler_company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("crawler_company.id", ondelete="CASCADE"), nullable=False
    )

    # Exact TalentX CSV-equivalent fields
    job_title: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_title: Mapped[str] = mapped_column(String(255), nullable=False)
    job_url: Mapped[str] = mapped_column(String(1000), nullable=False)
    canonical_url: Mapped[str] = mapped_column(String(1000), nullable=False, index=True)
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    work_type: Mapped[str] = mapped_column(String(20), nullable=False, default="Unknown")
    jd_source: Mapped[str] = mapped_column(String(100), nullable=False)
    jd_checked: Mapped[date] = mapped_column(Date, nullable=False)
    posted_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    featured: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    job_description: Mapped[str] = mapped_column(Text, nullable=False)

    # Provenance, quality & deduplication metadata
    external_native_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    crawl_method: Mapped[str] = mapped_column(String(30), nullable=False)  # ATS_API | AI_WEB_SEARCH
    jd_completeness: Mapped[str] = mapped_column(String(20), nullable=False, default="FULL")  # FULL | SNIPPET
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    is_tech_role: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    company_match_confidence: Mapped[str] = mapped_column(String(16), nullable=False, default="HIGH")
    match_evidence: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Lifecycle
    job_status: Mapped[str] = mapped_column(String(20), nullable=False, default="OPEN")  # OPEN | CLOSED
    missed_crawl_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    # Intentionally NO onupdate=utc_now: bookkeeping updates (last_seen_at, jd_checked, missed_crawl_count)
    # must not bump updated_at; only substantive exported field or status changes set updated_at explicitly.
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, nullable=False
    )

    crawler_company: Mapped[CrawlerCompany] = relationship(back_populates="jobs")


class CrawlBatch(Base):
    """Tracks a background crawl batch triggered via API or schedule."""

    __tablename__ = "crawl_batch"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    trigger_type: Mapped[str] = mapped_column(String(30), nullable=False)  # API_MANUAL | SCHEDULED
    mode: Mapped[str] = mapped_column(String(30), nullable=False, default="ATS_FIRST")  # ATS_FIRST | ALL_PLATFORMS
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="QUEUED")  # QUEUED | RUNNING | COMPLETED | PARTIAL | FAILED

    companies_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    companies_done: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    companies_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ats_hits: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_search_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_imported: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_updated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_skipped_dup: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_filtered_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_closed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utc_now, onupdate=utc_now, nullable=False
    )

    tasks: Mapped[list["CrawlTask"]] = relationship(back_populates="batch", cascade="all, delete-orphan")


class CrawlTask(Base):
    """Per-company execution record inside a CrawlBatch."""

    __tablename__ = "crawl_task"
    __table_args__ = (Index("idx_crawl_task_batch_status", "batch_id", "status"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    batch_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("crawl_batch.id", ondelete="CASCADE"), nullable=False
    )
    crawler_company_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("crawler_company.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="QUEUED")  # QUEUED | RUNNING | COMPLETED | FAILED | SKIPPED_BUDGET
    used_ats: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    used_ai_search: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    jobs_discovered: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_imported: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_updated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_skipped_dup: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_filtered_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    jobs_closed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now, nullable=False)

    batch: Mapped[CrawlBatch] = relationship(back_populates="tasks")
