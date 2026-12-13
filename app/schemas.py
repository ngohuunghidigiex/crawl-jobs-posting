from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

# ---- Companies Sync ----

class CompanySyncItem(BaseModel):
    company_id: str = Field(..., min_length=1, max_length=64, description="TalentX sales_lead.id")
    company_name: str = Field(..., min_length=1, max_length=255)
    website: str | None = Field(default=None, max_length=500)
    linkedin_url: str | None = Field(default=None, max_length=500)
    apollo_account_id: str | None = Field(default=None, max_length=64)
    apollo_organization_id: str | None = Field(default=None, max_length=64)


class CompanySyncRequest(BaseModel):
    companies: list[CompanySyncItem] = Field(..., min_length=1, max_length=500)


class CompanySyncResultItem(BaseModel):
    company_id: str
    crawler_company_id: str
    action: Literal["CREATED", "UPDATED", "MERGED_EXISTING"]
    merged_by: str | None = None
    canonical_domain: str | None = None
    linkedin_slug: str | None = None


class CompanySyncResponse(BaseModel):
    total: int
    created: int
    updated: int
    merged_existing: int
    items: list[CompanySyncResultItem]


class CompanyDetailItem(BaseModel):
    crawler_company_id: str
    company_name: str
    website: str | None = None
    canonical_domain: str | None = None
    linkedin_url: str | None = None
    linkedin_slug: str | None = None
    ats_provider: str | None = None
    ats_slug: str | None = None
    last_crawled_at: datetime | None = None
    last_crawl_status: str | None = None
    linked_company_ids: list[str]
    open_jobs_count: int


class CompanyDeleteResponse(BaseModel):
    company_id: str
    crawler_company_id: str
    company_deleted: bool
    remaining_mappings: int


# ---- Crawl Trigger & Batches ----

class CrawlTriggerRequest(BaseModel):
    company_ids: list[str] = Field(
        default_factory=list,
        max_length=200,
        description="Specific TalentX company_ids to crawl. Ignored when all_stale=true.",
    )
    all_stale: bool = Field(
        default=False,
        description="When true, queues companies never crawled or older than cooldown_hours.",
    )
    mode: Literal["ATS_FIRST", "ALL_PLATFORMS"] = "ATS_FIRST"
    cooldown_hours: int | None = Field(default=None, ge=0, le=720)
    force: bool = Field(default=False, description="Bypass cooldown when crawling specific company_ids.")
    run_inline: bool = Field(
        default=False,
        description="Debug/testing flag: execute crawl synchronously instead of enqueuing ARQ worker.",
    )


class CrawlTaskResponse(BaseModel):
    id: str
    crawler_company_id: str
    company_name: str | None = None
    company_ids: list[str] = Field(default_factory=list)
    status: str
    used_ats: bool
    used_ai_search: bool
    jobs_discovered: int
    jobs_imported: int
    jobs_updated: int
    jobs_skipped_dup: int
    jobs_filtered_out: int
    jobs_closed: int
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class CrawlBatchResponse(BaseModel):
    id: str
    trigger_type: str
    mode: str
    status: str
    companies_total: int
    companies_done: int
    companies_failed: int
    ats_hits: int
    ai_search_calls: int
    jobs_discovered: int
    jobs_imported: int
    jobs_updated: int
    jobs_skipped_dup: int
    jobs_filtered_out: int
    jobs_closed: int
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    tasks: list[CrawlTaskResponse] = Field(default_factory=list)


# ---- Jobs Pull API (CSV-Equivalent Output for TalentX) ----

class CrawledJobItem(BaseModel):
    """1-to-1 CSV-equivalent job payload consumed by TalentX."""

    job_id: str
    company_id: str
    apollo_account_id: str | None = None
    apollo_organization_id: str | None = None
    company_name: str
    job_title: str
    job_url: str
    location: str | None = None
    work_type: str
    jd_source: str
    jd_checked: date
    featured: bool
    job_description: str

    # Helpful sync metadata
    posted_date: date | None = None
    job_status: str
    jd_completeness: str
    company_match_confidence: str
    match_evidence: str | None = None
    is_tech_role: bool
    first_seen_at: datetime
    updated_at: datetime


class JobsPullResponse(BaseModel):
    items: list[CrawledJobItem]
    count: int
    next_cursor: str | None = None
    has_more: bool


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    database: str
    redis: str
    openai_configured: bool
    ai_mode: str
    search_provider: str
    agent_browser_available: bool = False
    jina_reader_enabled: bool = True
    discovery_layers: list[str] = Field(default_factory=list)
    allowed_work_types: list[str]
    crawl_concurrency: int
    daily_ai_search_cap: int
    daily_ai_search_used: int
    scheduled_crawl_enabled: bool
    scheduled_crawl_mode: str
    scheduled_crawl_window: str
    scheduled_crawl_batch_size: int
    within_schedule_window: bool
