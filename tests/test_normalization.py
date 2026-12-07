from app.normalization import (
    build_stable_job_id,
    canonicalize_url,
    extract_canonical_domain,
    extract_linkedin_slug,
    jaccard_similarity,
    normalize_company_name,
    normalize_job_title,
    normalize_work_type,
)


def test_canonical_domain_extracts_clean_host_and_blocks_generic():
    assert extract_canonical_domain("https://www.KiteRobotics.com/careers?utm_source=x") == "kiterobotics.com"
    assert extract_canonical_domain("acme.io") == "acme.io"
    assert extract_canonical_domain("https://www.linkedin.com/company/acme") is None
    assert extract_canonical_domain("https://gmail.com") is None
    assert extract_canonical_domain("https://boards.greenhouse.io/acme") is None


def test_linkedin_slug_extraction():
    assert extract_linkedin_slug("https://www.linkedin.com/company/Kite-Robotics/jobs/") == "kite-robotics"
    assert extract_linkedin_slug("https://linkedin.com/company/stripe?trk=123") == "stripe"
    assert extract_linkedin_slug("https://example.com/about") is None


def test_normalize_company_and_job_title():
    assert normalize_company_name("Nimbus Robotics Pte. Ltd.") == "nimbus robotics"
    assert normalize_company_name("Acme Labs, Inc.") == "acme"
    assert normalize_job_title("Senior Backend Engineer (Remote)") == "senior backend engineer"
    assert normalize_job_title("Senior Backend Engineer - Hybrid") == "senior backend engineer"


def test_canonicalize_url_strips_tracking():
    a = canonicalize_url("https://www.acme.io/jobs/123/?utm_source=linkedin&gh_src=abc#apply")
    b = canonicalize_url("https://acme.io/jobs/123")
    assert a == b == "https://acme.io/jobs/123"


def test_normalize_work_type():
    assert normalize_work_type(None, location="Singapore (Remote)") == "Remote"
    assert normalize_work_type("hybrid", location="New York") == "Hybrid"
    assert normalize_work_type(None, location="San Francisco, CA", jd_text="This is a 100% remote position.") == "Remote"
    assert normalize_work_type("On-site", location="Austin, TX") == "Onsite"
    assert normalize_work_type(None, location="London, UK") == "Unknown"


def test_stable_job_id_and_jaccard():
    jid1 = build_stable_job_id("gh", "acme.io", "gh:acme:999")
    jid2 = build_stable_job_id("gh", "acme.io", "gh:acme:999")
    assert jid1 == jid2
    assert jid1.startswith("cw-gh-")
    assert len(jid1) <= 64

    sim = jaccard_similarity(
        "Senior Backend Engineer Java Spring Boot MySQL Redis AWS Kubernetes",
        "Senior Backend Engineer Java Spring Boot MySQL Redis AWS Docker",
    )
    assert sim > 0.75
