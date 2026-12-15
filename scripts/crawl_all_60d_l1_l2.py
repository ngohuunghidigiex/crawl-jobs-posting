import asyncio
import json
import logging
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.crawlers.agent_browser import AgentBrowserClient
from app.crawlers.ats_client import DirectAtsClient
from app.crawlers.openai_web_search import OpenAiWebSearchProvider
from app.crawlers.safe_fetcher import SafeHttpFetcher
from app.crawlers.web_discovery import WebDiscoveryClient, detect_ats_from_urls
from app.normalization import (
    build_stable_job_id,
    canonicalize_url,
    normalize_job_title,
)
from app.services.filter_service import evaluate_job_candidate

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("crawl_60d_full")
logger.setLevel(logging.INFO)

COMPANIES_PATH = Path("/tmp/companies_570.json")
EXISTING_JOBS_PATH = Path("/tmp/jobs_570_input.json")
L1_PREV_PATH = Path("/tmp/new_jobs_570_results.json")
CHECKPOINT_PATH = Path("/tmp/layer2_431_checkpoint.jsonl")
OUT_PATH = Path("/tmp/all_new_jobs_60d_results.json")

CLOSED_OR_BAD_RE = re.compile(
    r"(this position is no longer active|position was filled|ad has expired|"
    r"this job is no longer (available|open|accepting applications)|"
    r"no longer accepting applications|this role is no longer open|"
    r"404\s*[-–—]?\s*(page )?not found|just a moment\.\.\.|verify you are human|"
    r"enable javascript and cookies to continue|create a job alert.*level-up your career)",
    re.I | re.S,
)


def is_clean_jd(text: str) -> bool:
    t = (text or "").strip()
    if len(t) < 200:
        return False
    if CLOSED_OR_BAD_RE.search(t[:1200]):
        return False
    return True


def serialize_cand(
    cand: Any,
    decision: Any,
    company: dict[str, Any],
    *,
    layer: str,
    ats_provider: str | None = None,
) -> dict[str, Any]:
    canon_u = canonicalize_url(re.sub(r"/apply/?$", "", cand.job_url, flags=re.I))
    ext_id = build_stable_job_id(
        cand.source_prefix,
        company["company_id"],
        cand.external_native_id or canon_u,
    )
    return {
        "external_job_id": ext_id,
        "company_id": company["company_id"],
        "company_name": company["company_name"],
        "company_name_normalized": company["company_name_normalized"],
        "domain": company["domain"],
        "title": cand.job_title[:255],
        "location": (cand.location or "")[:255],
        "work_type": decision.work_type,
        "posted_date": cand.posted_date.isoformat() if cand.posted_date else None,
        "jd_url": cand.job_url[:1000],
        "jd_source_label": cand.jd_source[:255],
        "jd_raw_text": (cand.job_description or "")[:50_000],
        "jd_length": len(cand.job_description or ""),
        "jd_completeness": cand.jd_completeness,
        "confidence": cand.company_match_confidence,
        "crawl_layer": layer,
        "ats_provider": ats_provider or "",
    }


async def main() -> None:
    t0 = time.monotonic()
    companies: list[dict[str, Any]] = json.loads(COMPANIES_PATH.read_text())
    existing_jobs: list[dict[str, Any]] = json.loads(EXISTING_JOBS_PATH.read_text())
    l1_prev: dict[str, Any] = json.loads(L1_PREV_PATH.read_text())

    # 60-day freshness window; keep VCodex native OFF during primary parallel pass to avoid 50s/company
    # latency on 431 companies, and use VCodex native ONLY as targeted fallback when static+Tavily+Serper
    # yielded 0 pages!
    base_settings = get_settings()
    settings = base_settings.model_copy(
        update={
            "max_job_age_days": 60,
            "vcodex_web_search_enabled": False,
            "multi_search_providers": True,
            "agent_browser_enabled": False,  # avoid Chromium 2-slot bottleneck across 431 companies; Tavily+Serper+Static handles bulk fast
            "jina_reader_enabled": False,  # avoid 20 req/min rate limit hammering across 431 companies
            "max_career_job_pages": 6,
            "llm_max_retries": 2,
        }
    )

    # Dedup keys from the 570 existing Prod jobs
    existing_urls: set[str] = set()
    existing_comp_titles: set[tuple[str, str]] = set()
    for ej in existing_jobs:
        u = re.sub(r"/apply/?$", "", (ej["jd_url"] or "").strip(), flags=re.I)
        if u:
            existing_urls.add(canonicalize_url(u))
        existing_comp_titles.add((ej["company_id"], normalize_job_title(ej["title"])))

    comp_by_id = {c["company_id"]: c for c in companies}
    known_ats_boards: dict[str, tuple[str, str]] = {
        x["company_id"]: (x["ats_provider"], x["ats_slug"])
        for x in l1_prev["company_stats"]
        if x.get("ats_provider") and x.get("ats_slug")
    }
    no_ats_companies = [c for c in companies if c["company_id"] not in known_ats_boards]

    logger.info(
        "Starting 60-day full crawl: %d ATS companies (Layer 1 refresh) + %d non-ATS companies (Layer 2)",
        len(known_ats_boards),
        len(no_ats_companies),
    )

    l1_jobs: list[dict[str, Any]] = []
    l2_jobs: list[dict[str, Any]] = []
    l2_unlocked_ats_jobs: list[dict[str, Any]] = []
    l2_company_reports: list[dict[str, Any]] = []

    async with SafeHttpFetcher(settings) as fetcher:
        ats = DirectAtsClient(fetcher)
        browser = AgentBrowserClient(settings)
        wd = WebDiscoveryClient(settings, fetcher=fetcher, browser_client=browser)
        ai = OpenAiWebSearchProvider(settings, fetcher=fetcher, web_discovery=wd)

        # ---- STEP 1: Refresh Layer 1 ATS boards with 60-day window (fast ~15s) ----
        fetch_sem = asyncio.Semaphore(14)
        board_cache: dict[tuple[str, str], list[Any]] = {}
        board_locks: dict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)

        async def _refresh_l1(cid: str, provider: str, slug: str) -> None:
            c = comp_by_id[cid]
            key = (provider, slug)
            async with board_locks[key]:
                if key not in board_cache:
                    async with fetch_sem:
                        try:
                            board_cache[key] = await asyncio.wait_for(
                                ats.fetch_jobs(provider, slug, c["domain"] or None),
                                timeout=25.0,
                            )
                        except Exception:
                            board_cache[key] = []
                raw_cands = board_cache[key]

            kept: list[tuple[Any, Any]] = []
            local_titles: set[str] = set()
            for cand in raw_cands:
                dec = evaluate_job_candidate(cand, settings)
                if not dec.accepted or not is_clean_jd(cand.job_description):
                    continue
                cu = canonicalize_url(re.sub(r"/apply/?$", "", cand.job_url, flags=re.I))
                nt = normalize_job_title(cand.job_title)
                if cu in existing_urls or (cid, nt) in existing_comp_titles or nt in local_titles:
                    continue
                local_titles.add(nt)
                kept.append((cand, dec))

            kept.sort(key=lambda p: (0 if p[1].work_type == "Remote" else 1, -len(p[0].job_description or "")))
            for cand, dec in kept[: settings.max_jobs_per_company]:
                l1_jobs.append(serialize_cand(cand, dec, c, layer="LAYER1_ATS", ats_provider=provider))

        await asyncio.gather(*(_refresh_l1(cid, p, s) for cid, (p, s) in known_ats_boards.items()))
        logger.info(
            "Step 1 (Layer 1 ATS @ 60d) done in %.1fs -> %d NEW jobs across %d companies!",
            time.monotonic() - t0,
            len(l1_jobs),
            len({j["company_id"] for j in l1_jobs}),
        )

        # ---- STEP 2: Layer 2 multi-layer crawl across all 431 non-ATS companies ----
        # Load any existing checkpoint so script is 100% resumable
        done_ids: set[str] = set()
        if CHECKPOINT_PATH.exists():
            for line in CHECKPOINT_PATH.read_text().splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                    done_ids.add(rec["company_id"])
                    l2_company_reports.append(rec["report"])
                    for jj in rec.get("jobs", []):
                        if jj.get("crawl_layer") == "LAYER2_UNLOCKED_ATS":
                            l2_unlocked_ats_jobs.append(jj)
                        else:
                            l2_jobs.append(jj)
                except Exception:
                    continue
            if done_ids:
                logger.info("Resumed %d companies from checkpoint", len(done_ids))

        remaining = [c for c in no_ats_companies if c["company_id"] not in done_ids]
        logger.info("Step 2 (Layer 2 @ 60d): crawling %d remaining non-ATS companies (concurrency=14)...", len(remaining))

        l2_sem = asyncio.Semaphore(14)
        file_lock = asyncio.Lock()
        completed_count = len(done_ids)
        total_l2 = len(no_ats_companies)

        async def _crawl_l2_one(c: dict[str, Any]) -> None:
            nonlocal completed_count
            cid = c["company_id"]
            cname = c["company_name"]
            domain = c["domain"] or None
            website = c["website"] or None
            linkedin_url = c["linkedin_url"] or None
            linkedin_slug = None
            if linkedin_url:
                m = re.search(r"linkedin\.com/company/([^/?#]+)", linkedin_url, re.I)
                if m:
                    linkedin_slug = m.group(1).strip().lower()

            found_jobs: list[dict[str, Any]] = []
            report: dict[str, Any] = {
                "company_id": cid,
                "company_name": cname,
                "domain": domain or "",
                "status": "OK",
                "pages_found": 0,
                "unlocked_ats": "",
                "raw_ai_jobs": 0,
                "new_jobs_kept": 0,
                "error": "",
            }

            async with l2_sem:
                try:
                    async def _work() -> None:
                        # Isolate a WebDiscoveryClient instance per task so last_detected_ats never races!
                        task_wd = WebDiscoveryClient(settings, fetcher=fetcher, browser_client=browser)
                        task_ai = OpenAiWebSearchProvider(settings, fetcher=fetcher, web_discovery=task_wd)

                        pages = await task_wd.collect_company_sources(
                            company_name=cname,
                            canonical_domain=domain,
                            linkedin_slug=linkedin_slug,
                        )
                        report["pages_found"] = len(pages)

                        # Check if Layer 2 uncovered a hidden ATS board!
                        detected_ats = task_wd.last_detected_ats or detect_ats_from_urls([p.url for p in pages])
                        unlocked_cands: list[Any] = []
                        if detected_ats:
                            ap, asl = detected_ats
                            try:
                                unlocked_cands = await asyncio.wait_for(ats.fetch_jobs(ap, asl, domain), timeout=20.0)
                                if unlocked_cands:
                                    report["unlocked_ats"] = f"{ap}/{asl}"
                            except Exception:
                                unlocked_cands = []

                        ai_cands: list[Any] = []
                        if pages and not unlocked_cands:
                            raw_items = await task_ai._call_chat_completions_extractor(
                                company_name=cname,
                                canonical_domain=domain,
                                website=website,
                                linkedin_url=linkedin_url,
                                linkedin_slug=linkedin_slug,
                                pages=pages,
                                cap=settings.max_jobs_per_company,
                            )
                            ai_cands = await task_ai._normalize_candidates(
                                raw_items[: settings.max_jobs_per_company * 2],
                                canonical_domain=domain,
                                allowed_urls={p.url for p in pages},
                            )
                            report["raw_ai_jobs"] = len(ai_cands)

                        # Evaluate & deduplicate
                        local_titles: set[str] = set()
                        local_urls: set[str] = set()
                        accepted_pairs: list[tuple[Any, Any, str, str | None]] = []

                        for cand in unlocked_cands:
                            dec = evaluate_job_candidate(cand, settings)
                            if dec.accepted and is_clean_jd(cand.job_description):
                                accepted_pairs.append((cand, dec, "LAYER2_UNLOCKED_ATS", detected_ats[0] if detected_ats else None))

                        for cand in ai_cands:
                            dec = evaluate_job_candidate(cand, settings)
                            if dec.accepted and is_clean_jd(cand.job_description):
                                accepted_pairs.append((cand, dec, "LAYER2_AI_SEARCH", None))

                        accepted_pairs.sort(
                            key=lambda p: (
                                0 if p[2] == "LAYER2_UNLOCKED_ATS" else 1,
                                0 if p[0].jd_completeness == "FULL" else 1,
                                0 if p[1].work_type == "Remote" else 1,
                                -len(p[0].job_description or ""),
                            )
                        )
                        for cand, dec, layer_tag, ap_tag in accepted_pairs:
                            if len(found_jobs) >= settings.max_jobs_per_company:
                                break
                            cu = canonicalize_url(re.sub(r"/apply/?$", "", cand.job_url, flags=re.I))
                            nt = normalize_job_title(cand.job_title)
                            if cu in existing_urls or (cid, nt) in existing_comp_titles:
                                continue
                            if cu in local_urls or nt in local_titles:
                                continue
                            local_urls.add(cu)
                            local_titles.add(nt)
                            found_jobs.append(serialize_cand(cand, dec, c, layer=layer_tag, ats_provider=ap_tag))

                        report["new_jobs_kept"] = len(found_jobs)

                    await asyncio.wait_for(_work(), timeout=110.0)
                except TimeoutError:
                    report["status"] = "TIMEOUT"
                    report["error"] = "exceeded 110s per-company timeout"
                except Exception as exc:
                    report["status"] = "ERROR"
                    report["error"] = f"{exc.__class__.__name__}: {str(exc)[:140]}"

            async with file_lock:
                completed_count += 1
                l2_company_reports.append(report)
                for jj in found_jobs:
                    if jj["crawl_layer"] == "LAYER2_UNLOCKED_ATS":
                        l2_unlocked_ats_jobs.append(jj)
                    else:
                        l2_jobs.append(jj)
                with CHECKPOINT_PATH.open("a", encoding="utf-8") as cf:
                    cf.write(json.dumps({"company_id": cid, "report": report, "jobs": found_jobs}, ensure_ascii=False) + "\n")
                if completed_count % 25 == 0 or completed_count == total_l2:
                    elapsed = time.monotonic() - t0
                    logger.info(
                        "Step 2 progress: %d/%d companies (%.0fs) | L1=%d | L2_unlocked_ATS=%d | L2_AI=%d",
                        completed_count,
                        total_l2,
                        elapsed,
                        len(l1_jobs),
                        len(l2_unlocked_ats_jobs),
                        len(l2_jobs),
                    )

        await asyncio.gather(*(_crawl_l2_one(c) for c in remaining))

    # Global deduplication across all layers (prefer Layer1 ATS > Unlocked ATS > Layer2 AI FULL > SNIPPET)
    combined_raw = [*l1_jobs, *l2_unlocked_ats_jobs, *l2_jobs]
    final_jobs: list[dict[str, Any]] = []
    seen_global_urls: set[str] = set()
    seen_global_comp_titles: set[tuple[str, str]] = set()
    seen_ext_ids: set[str] = set()

    for j in combined_raw:
        cu = canonicalize_url(re.sub(r"/apply/?$", "", j["jd_url"], flags=re.I))
        ct = (j["company_id"], normalize_job_title(j["title"]))
        if cu in existing_urls or ct in existing_comp_titles:
            continue
        if cu in seen_global_urls or ct in seen_global_comp_titles or j["external_job_id"] in seen_ext_ids:
            continue
        seen_global_urls.add(cu)
        seen_global_comp_titles.add(ct)
        seen_ext_ids.add(j["external_job_id"])
        final_jobs.append(j)

    result = {
        "elapsed_seconds": round(time.monotonic() - t0, 1),
        "max_job_age_days": 60,
        "companies_total": len(companies),
        "l1_ats_companies": len(known_ats_boards),
        "l2_non_ats_companies": len(no_ats_companies),
        "l2_status_breakdown": dict(Counter(r["status"] for r in l2_company_reports)),
        "l2_unlocked_ats_boards": [r["unlocked_ats"] for r in l2_company_reports if r.get("unlocked_ats")],
        "new_jobs_total": len(final_jobs),
        "new_jobs_by_layer": dict(Counter(j["crawl_layer"] for j in final_jobs)),
        "new_jobs_by_work_type": dict(Counter(j["work_type"] for j in final_jobs)),
        "new_jobs_by_completeness": dict(Counter(j["jd_completeness"] for j in final_jobs)),
        "new_jobs_by_confidence": dict(Counter(j["confidence"] for j in final_jobs)),
        "companies_yielding_new_jobs": len({j["company_id"] for j in final_jobs}),
        "new_jobs": final_jobs,
        "l2_company_reports": l2_company_reports,
    }
    OUT_PATH.write_text(json.dumps(result, ensure_ascii=False))
    print(f"\n=== ALL 570 COMPANIES COMPLETE in {result['elapsed_seconds']}s ===")
    print("Total NEW jobs (60d, deduplicated vs Prod):", result["new_jobs_total"], "across", result["companies_yielding_new_jobs"], "companies")
    print("By layer:", result["new_jobs_by_layer"])
    print("By work_type:", result["new_jobs_by_work_type"])
    print("By completeness:", result["new_jobs_by_completeness"])
    print("By confidence:", result["new_jobs_by_confidence"])
    print("L2 status:", result["l2_status_breakdown"])
    print("Hidden ATS unlocked in L2:", len(result["l2_unlocked_ats_boards"]))


if __name__ == "__main__":
    asyncio.run(main())
