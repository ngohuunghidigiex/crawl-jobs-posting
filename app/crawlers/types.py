from dataclasses import dataclass
from datetime import date


@dataclass(slots=True)
class RawJobCandidate:
    """Normalized raw job returned by either Layer 1 (Direct ATS) or Layer 2 (OpenAI Web Search)."""

    job_title: str
    job_url: str
    jd_source: str
    crawl_method: str  # ATS_API | AI_WEB_SEARCH
    job_description: str
    location: str | None = None
    work_type: str | None = None
    posted_date: date | None = None
    external_native_id: str | None = None
    jd_completeness: str = "FULL"  # FULL | SNIPPET
    company_match_confidence: str = "HIGH"  # HIGH | MEDIUM | LOW
    match_evidence: str | None = None
    source_prefix: str = "web"


@dataclass(slots=True)
class AtsDetectionResult:
    provider: str  # GREENHOUSE | LEVER | ASHBY | WORKABLE | SMARTRECRUITERS
    slug: str
