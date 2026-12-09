import re
from dataclasses import dataclass
from datetime import date, timedelta

from app.config import Settings
from app.crawlers.types import RawJobCandidate
from app.normalization import normalize_work_type

# Roles clearly belonging to TalentX's technical / AI-native ICP
TECH_POSITIVE_RE = re.compile(
    r"\b("
    r"engineer|engineering|developer|programmer|architect|devops|sre|"
    r"site reliability|platform|infrastructure|cloud|kubernetes|k8s|"
    r"backend|back[- ]end|frontend|front[- ]end|full[- ]?stack|"
    r"software|web|mobile|ios|android|flutter|react|angular|vue|node\.?js|"
    r"python|java|golang|rust|ruby|php|\.net|c\+\+|scala|typescript|"
    r"ai|ml|machine learning|deep learning|llm|nlp|computer vision|genai|generative ai|"
    r"data scientist|data engineer|data analyst|analytics engineer|mlops|"
    r"qa|quality assurance|sdet|test automation|automation engineer|"
    r"security|cybersecurity|appsec|infosec|devsecops|blockchain|web3|solidity|"
    r"embedded|firmware|robotics|cto|vp of engineering|head of engineering|"
    r"tech lead|technical lead|engineering manager|"
    r"product manager|product designer|ui/ux|ux designer|ui designer|solutions architect|scrum master"
    r")\b",
    re.IGNORECASE,
)

# Roles clearly outside TalentX's technical ICP (rejected unless matched strongly as technical)
NON_TECH_NEGATIVE_RE = re.compile(
    r"\b("
    r"account executive|sales representative|sales manager|sales development|sdr|bdr|"
    r"business development|account manager|customer success|customer support|support specialist|"
    r"recruiter|talent acquisition|human resources|hr manager|people operations|people partner|"
    r"chief of staff|principal consultant|management consultant|"
    r"accountant|accounting|finance|financial analyst|controller|bookkeeper|payroll|tax|"
    r"legal|counsel|attorney|paralegal|compliance officer|contracts manager|contract manager|"
    r"procurement|partnerships|partner manager|community lead|community manager|events manager|"
    r"revenue operations|revops|deal desk|investor relations|communications|public relations|"
    r"marketing|growth marketing|content writer|copywriter|social media|brand manager|seo specialist|pr manager|"
    r"office manager|executive assistant|administrative assistant|receptionist|facilities|"
    r"driver|warehouse|nurse|physician|chef|barista|cashier|retail|store manager|supply chain|logistics"
    r")\b",
    re.IGNORECASE,
)

CONFIDENCE_RANK = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}


@dataclass(slots=True)
class FilterDecision:
    accepted: bool
    reason: str | None
    is_tech_role: bool
    work_type: str
    featured: bool


def is_tech_role(title: str, jd_text: str | None = None) -> bool:
    """Classify whether a job posting matches TalentX's technical / product engineering ICP."""
    t = (title or "").strip()
    if not t:
        return False
    has_tech_title = bool(TECH_POSITIVE_RE.search(t))
    has_non_tech_title = bool(NON_TECH_NEGATIVE_RE.search(t))

    # Reject obvious non-tech titles like "Sales Engineer" only if clearly non-tech; keep "Sales Engineer"?
    # Prefer strict technical engineering roles: if non-tech keyword appears without core engineering words, reject.
    if has_non_tech_title and not re.search(
        r"\b(software|backend|frontend|fullstack|full[- ]stack|ai|ml|data|devops|qa|sdet|cloud|security|platform|developer|architect)\b",
        t,
        re.IGNORECASE,
    ):
        return False

    if has_tech_title:
        return True

    return False


def evaluate_job_candidate(
    candidate: RawJobCandidate,
    settings: Settings,
    *,
    today: date | None = None,
) -> FilterDecision:
    """Apply TalentX ICP filter rules (Tech role + Remote/Hybrid + freshness + entity confidence)."""
    now_date = today or date.today()
    work_type = normalize_work_type(
        candidate.work_type,
        location=candidate.location,
        title=candidate.job_title,
        jd_text=candidate.job_description,
    )
    tech = is_tech_role(candidate.job_title, candidate.job_description)

    # 1. Entity match confidence check (prevents cross-company pollution)
    conf = (candidate.company_match_confidence or "LOW").upper()
    if CONFIDENCE_RANK.get(conf, 0) < CONFIDENCE_RANK["MEDIUM"]:
        return FilterDecision(
            accepted=False,
            reason="LOW_COMPANY_MATCH_CONFIDENCE",
            is_tech_role=tech,
            work_type=work_type,
            featured=False,
        )

    # 2. Tech ICP gate
    if settings.only_tech_roles and not tech:
        return FilterDecision(
            accepted=False,
            reason="NON_TECH_ROLE",
            is_tech_role=False,
            work_type=work_type,
            featured=False,
        )

    # 3. Work type gate (Remote / Hybrid by default)
    allowed = settings.allowed_work_type_set
    if work_type == "Unknown":
        if not settings.include_unknown_work_type:
            return FilterDecision(
                accepted=False,
                reason="UNKNOWN_WORK_TYPE",
                is_tech_role=tech,
                work_type=work_type,
                featured=False,
            )
    elif work_type not in allowed:
        return FilterDecision(
            accepted=False,
            reason=f"DISALLOWED_WORK_TYPE:{work_type}",
            is_tech_role=tech,
            work_type=work_type,
            featured=False,
        )

    # 4. Freshness gate
    if candidate.posted_date is not None:
        cutoff = now_date - timedelta(days=settings.max_job_age_days)
        if candidate.posted_date < cutoff:
            return FilterDecision(
                accepted=False,
                reason="STALE_POSTED_DATE",
                is_tech_role=tech,
                work_type=work_type,
                featured=False,
            )

    featured = (
        settings.auto_feature_remote_tech
        and work_type == "Remote"
        and tech
        and candidate.jd_completeness == "FULL"
        and conf == "HIGH"
    )
    return FilterDecision(
        accepted=True,
        reason=None,
        is_tech_role=tech,
        work_type=work_type,
        featured=featured,
    )
