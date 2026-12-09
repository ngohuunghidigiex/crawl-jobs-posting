import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Generic email/social/aggregator domains that must NEVER be treated as a company's canonical website.
GENERIC_DOMAINS = {
    "gmail.com",
    "yahoo.com",
    "hotmail.com",
    "outlook.com",
    "icloud.com",
    "protonmail.com",
    "linkedin.com",
    "facebook.com",
    "twitter.com",
    "x.com",
    "instagram.com",
    "github.com",
    "youtube.com",
    "medium.com",
    "crunchbase.com",
    "angel.co",
    "wellfound.com",
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "workable.com",
    "smartrecruiters.com",
    "breezy.hr",
    "recruitee.com",
    "pinpointhq.com",
    "indeed.com",
    "glassdoor.com",
}

LEGAL_SUFFIX_RE = re.compile(
    r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|pte|pty|corp|corporation|co|company|"
    r"gmbh|s\.a|sarl|bv|b\.v|ag|plc|lp|llp|holdings|group|technologies|technology|labs)\b\.?",
    re.IGNORECASE,
)

TRACKING_QUERY_PREFIXES = ("utm_", "gh_src", "gh_jid", "ref", "source", "fbclid", "gclid", "trk", "rx_")
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
WHITESPACE_RE = re.compile(r"\s+")
LINKEDIN_COMPANY_RE = re.compile(r"linkedin\.com/(?:company|school|showcase)/([^/?#]+)", re.IGNORECASE)


def extract_canonical_domain(website: str | None) -> str | None:
    """Extract normalized root/host domain (lowercased, without www.) or None if invalid/generic."""
    if not website or not website.strip():
        return None
    raw = website.strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        return None
    if host.startswith("www."):
        host = host[4:]
    if not host or any(part == "" for part in host.split(".")):
        return None

    # Block generic / social / ATS domains from becoming the company identity key
    for generic in GENERIC_DOMAINS:
        if host == generic or host.endswith(f".{generic}"):
            return None
    return host[:255]


def extract_linkedin_slug(linkedin_url: str | None) -> str | None:
    """Extract canonical company slug from a LinkedIn company URL."""
    if not linkedin_url or not linkedin_url.strip():
        return None
    match = LINKEDIN_COMPANY_RE.search(linkedin_url.strip())
    if not match:
        return None
    slug = match.group(1).strip().lower().strip("/")
    return slug[:255] if slug else None


def normalize_company_name(name: str | None) -> str:
    """Normalize company name for fallback comparisons by stripping legal suffixes and punctuation."""
    if not name:
        return ""
    cleaned = LEGAL_SUFFIX_RE.sub(" ", name.lower())
    cleaned = NON_ALNUM_RE.sub(" ", cleaned)
    return WHITESPACE_RE.sub(" ", cleaned).strip()[:255]


def normalize_job_title(title: str | None) -> str:
    """Normalize job title for cross-platform deduplication."""
    if not title:
        return ""
    cleaned = title.lower()
    # Strip trailing parenthetical work-type tags like "(Remote)" or "[Hybrid]"
    cleaned = re.sub(r"[\(\[\-]\s*(remote|hybrid|onsite|on-site|full[- ]time|contract)\s*[\)\]]?", " ", cleaned)
    cleaned = NON_ALNUM_RE.sub(" ", cleaned)
    return WHITESPACE_RE.sub(" ", cleaned).strip()[:255]


def canonicalize_url(url: str | None) -> str:
    """Normalize a job URL by stripping tracking params, fragments, and trailing slashes."""
    if not url or not url.strip():
        return ""
    raw = url.strip()
    try:
        parsed = urlparse(raw)
    except ValueError:
        return raw[:1000]
    scheme = (parsed.scheme or "https").lower()
    netloc = (parsed.netloc or "").lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path.rstrip("/") or "/"
    kept_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith(TRACKING_QUERY_PREFIXES)
    ]
    kept_query.sort()
    query = urlencode(kept_query)
    return urlunparse((scheme, netloc, path, "", query, ""))[:1000]


def normalize_work_type(raw: str | None, location: str | None = None, title: str | None = None, jd_text: str | None = None) -> str:
    """Normalize work type into TalentX's exact values: Remote | Hybrid | Onsite | Unknown."""
    combined_explicit = " ".join(p for p in (raw, title, location) if p).lower()
    if any(tok in combined_explicit for tok in ("hybrid", "flexible office", "days in office", "2-3 days")):
        return "Hybrid"
    if any(
        tok in combined_explicit
        for tok in ("remote", "work from home", "wfh", "distributed", "anywhere", "telecommute")
    ):
        return "Remote"
    if any(tok in combined_explicit for tok in ("onsite", "on-site", "in-office", "in office", "in-person")):
        return "Onsite"

    # Secondary check on JD body only for clear phrases
    if jd_text:
        snippet = jd_text[:2500].lower()
        if any(tok in snippet for tok in ("hybrid work", "hybrid role", "hybrid schedule", "hybrid position")):
            return "Hybrid"
        if any(
            tok in snippet
            for tok in (
                "100% remote",
                "fully remote",
                "remote-first",
                "remote first",
                "work remotely",
                "remote position",
                "remote role",
                "distributed team",
            )
        ):
            return "Remote"
        if any(tok in snippet for tok in ("on-site only", "onsite only", "in-office 5 days", "must work on-site")):
            return "Onsite"

    return "Unknown"


def compute_content_hash(title: str, description: str) -> str:
    norm = f"{normalize_job_title(title)}::{WHITESPACE_RE.sub(' ', (description or '').lower()).strip()[:4000]}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def build_stable_job_id(source_prefix: str, company_key: str, native_id_or_url: str) -> str:
    """Generate a deterministic, URL-safe job_id <= 64 chars for TalentX public_job.external_job_id."""
    prefix = NON_ALNUM_RE.sub("", source_prefix.lower())[:6] or "web"
    digest = hashlib.sha256(f"{company_key}|{native_id_or_url}".encode()).hexdigest()[:16]
    return f"cw-{prefix}-{digest}"


def tokenize_for_similarity(text: str) -> set[str]:
    if not text:
        return set()
    tokens = NON_ALNUM_RE.sub(" ", text.lower()).split()
    return {t for t in tokens if len(t) >= 3}


def jaccard_similarity(text_a: str, text_b: str) -> float:
    a = tokenize_for_similarity(text_a)
    b = tokenize_for_similarity(text_b)
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0
