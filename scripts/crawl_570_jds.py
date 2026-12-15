import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from app.config import get_settings
from app.crawlers.agent_browser import AgentBrowserClient
from app.crawlers.ats_client import ATS_URL_PATTERNS, DirectAtsClient
from app.crawlers.safe_fetcher import SafeHttpFetcher, html_to_clean_text
from app.normalization import canonicalize_url, normalize_job_title

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_570")
logger.setLevel(logging.INFO)

INPUT_PATH = Path("/tmp/jobs_570_input.json")
OUTPUT_PATH = Path("/tmp/jobs_570_results.json")

LOGIN_WALL_HOSTS = {"linkedin.com", "indeed.com", "glassdoor.com", "ziprecruiter.com"}

ANTIBOT_PATTERNS = re.compile(
    r"(just a moment\.\.\.|verify you are human|attention required!\s*\|\s*cloudflare|"
    r"enable javascript and cookies to continue|access denied|checking your browser|"
    r"please complete the security check|pardon our interruption|bot protection|cf-challenge)",
    re.IGNORECASE,
)

CLOSED_EXPIRED_PATTERNS = re.compile(
    r"(this job is no longer (available|open|accepting applications)|"
    r"job (has been |is )?(closed|expired|filled|removed|not found)|"
    r"position (has been |is )?(closed|filled|no longer available)|"
    r"no longer accepting applications|"
    r"the job you('re| are) looking for (is no longer|could not be found|doesn't exist)|"
    r"we couldn't find (that|this|the) (job|page|posting|role)|"
    r"404\s*[-–—]?\s*(page )?not found|"
    r"oops!?\s*(page|job) not found|"
    r"this posting (has expired|is closed|was removed))",
    re.IGNORECASE,
)

GENERIC_CAREERS_HOME_PATTERNS = re.compile(
    r"^(open positions|current openings|join our team|careers at |jobs at )",
    re.IGNORECASE,
)


def host_of(url: str) -> str:
    h = (urlparse(url).hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def is_login_wall(url: str) -> bool:
    h = host_of(url)
    return any(h == b or h.endswith(f".{b}") for b in LOGIN_WALL_HOSTS)


def clean_jd_text(text: str, max_chars: int = 50_000) -> str:
    lines = [" ".join(line.split()).strip() for line in (text or "").splitlines()]
    lines = [line for line in lines if line]
    return "\n".join(lines)[:max_chars].strip()


def assess_jd_text(text: str, title: str) -> tuple[str, str]:
    """Return (verdict, reason): verdict in {'OK', 'ANTIBOT', 'CLOSED', 'TOO_SHORT'}."""
    cleaned = clean_jd_text(text)
    if not cleaned:
        return "TOO_SHORT", "empty text"
    head = cleaned[:1500]
    if ANTIBOT_PATTERNS.search(head):
        return "ANTIBOT", "anti-bot / CAPTCHA challenge page"
    if len(cleaned) < 220:
        if CLOSED_EXPIRED_PATTERNS.search(cleaned):
            return "CLOSED", "short page indicates closed/expired/404"
        return "TOO_SHORT", f"extracted text too short ({len(cleaned)} chars)"
    if len(cleaned) < 1200 and CLOSED_EXPIRED_PATTERNS.search(head):
        return "CLOSED", "page indicates job is closed/expired/not found"
    # Even on longer pages (e.g. SPA chrome + "This job is no longer available" banner)
    if CLOSED_EXPIRED_PATTERNS.search(cleaned[:500]):
        return "CLOSED", "top banner indicates job closed/expired"
    return "OK", ""


def extract_jsonld_job_description(html: str) -> str | None:
    """Extract clean JD from schema.org JobPosting JSON-LD if embedded in the HTML."""
    soup = BeautifulSoup(html, "lxml")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        if not raw.strip() or "JobPosting" not in raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        nodes = data if isinstance(data, list) else [data]
        expanded: list[dict[str, Any]] = []
        for n in nodes:
            if isinstance(n, dict):
                if isinstance(n.get("@graph"), list):
                    expanded.extend(g for g in n["@graph"] if isinstance(g, dict))
                else:
                    expanded.append(n)
        for node in expanded:
            t = node.get("@type")
            types = t if isinstance(t, list) else [t]
            if any(str(x).lower() == "jobposting" for x in types if x):
                desc = node.get("description")
                if isinstance(desc, str) and len(desc.strip()) >= 150:
                    cleaned = html_to_clean_text(desc, max_chars=40_000)
                    if len(cleaned) >= 200:
                        return cleaned
    return None


def detect_board_from_job_url(url: str) -> tuple[str, str] | None:
    for provider, pattern in ATS_URL_PATTERNS:
        m = pattern.search(url)
        if m:
            slug = m.group(1).strip().strip("/")
            # Skip Workable short-link /j/<CODE> where regex captured "j" as slug
            if provider == "WORKABLE" and slug.lower() in {"j", "view"}:
                return None
            if slug:
                return provider, slug
    return None


def match_ats_candidate(job: dict[str, Any], candidates: list[Any]) -> Any | None:
    raw_url = job["jd_url"].strip()
    url_no_apply = re.sub(r"/apply/?$", "", raw_url, flags=re.IGNORECASE)
    target_canon = canonicalize_url(url_no_apply)
    target_title = normalize_job_title(job["title"])

    # 1. Exact canonical URL or native ID match
    for c in candidates:
        c_url = re.sub(r"/apply/?$", "", (c.job_url or "").strip(), flags=re.IGNORECASE)
        if canonicalize_url(c_url) == target_canon:
            return c
        nid = (c.external_native_id or "").strip()
        if nid and len(nid) >= 5 and nid.lower() in raw_url.lower():
            return c

    # 2. Exact normalized title match on same board
    for c in candidates:
        if normalize_job_title(c.job_title or "") == target_title:
            return c
    return None


async def main() -> None:
    t0 = time.monotonic()
    jobs: list[dict[str, Any]] = json.loads(INPUT_PATH.read_text())
    settings = get_settings()

    results: dict[str, dict[str, Any]] = {}
    for j in jobs:
        results[j["external_job_id"]] = {
            **{k: v for k, v in j.items() if k != "sheet1_jd"},
            "status": "PENDING",
            "method": "",
            "jd_raw_text": "",
            "jd_length": 0,
            "reason": "",
            "final_url": j["jd_url"],
        }

    # Pre-mark LinkedIn / login-walled hosts
    for j in jobs:
        if is_login_wall(j["jd_url"]):
            r = results[j["external_job_id"]]
            r["status"] = "BLOCKED_LOGIN"
            r["method"] = "SKIPPED_LOGIN_WALL"
            r["reason"] = f"Login-walled host ({host_of(j['jd_url'])})"

    async with SafeHttpFetcher(settings) as fetcher:
        ats = DirectAtsClient(fetcher)
        browser = AgentBrowserClient(settings)

        # ---- STAGE 1: Direct ATS JSON API (batched by unique board) ----
        board_to_jobs: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for j in jobs:
            if results[j["external_job_id"]]["status"] != "PENDING":
                continue
            det = detect_board_from_job_url(j["jd_url"])
            if det:
                board_to_jobs[det].append(j)

        logger.info("Stage 1 (Direct ATS): probing %d unique ATS boards covering %d jobs",
                    len(board_to_jobs), sum(len(v) for v in board_to_jobs.values()))
        ats_sem = asyncio.Semaphore(10)
        board_live_ok: set[tuple[str, str]] = set()

        async def _fetch_board(provider: str, slug: str, board_jobs: list[dict[str, Any]]) -> None:
            async with ats_sem:
                try:
                    cands = await ats.fetch_jobs(provider, slug, None)
                    if cands:
                        board_live_ok.add((provider, slug))
                except Exception as exc:
                    logger.debug("ATS board %s/%s failed: %s", provider, slug, exc)
                    return

                for j in board_jobs:
                    cand = match_ats_candidate(j, cands)
                    if cand and cand.job_description:
                        cleaned = clean_jd_text(cand.job_description)
                        verdict, reason = assess_jd_text(cleaned, j["title"])
                        if verdict == "OK":
                            r = results[j["external_job_id"]]
                            r["status"] = "FETCHED_FULL"
                            r["method"] = f"ATS_API_{provider}"
                            r["jd_raw_text"] = cleaned
                            r["jd_length"] = len(cleaned)
                            r["final_url"] = cand.job_url or j["jd_url"]

        await asyncio.gather(*(_fetch_board(p, s, bj) for (p, s), bj in board_to_jobs.items()))
        s1_ok = sum(1 for r in results.values() if r["status"] == "FETCHED_FULL")
        logger.info("Stage 1 complete in %.1fs: %d jobs fetched via Direct ATS API", time.monotonic() - t0, s1_ok)

        # ---- STAGE 2: Static HTTP + JSON-LD JobPosting (concurrency 15) ----
        pending_s2 = [j for j in jobs if results[j["external_job_id"]]["status"] == "PENDING"]
        logger.info("Stage 2 (Static HTTP + JSON-LD): fetching %d remaining jobs", len(pending_s2))
        http_sem = asyncio.Semaphore(15)
        browser_queue: list[dict[str, Any]] = []

        async def _fetch_static(j: dict[str, Any]) -> None:
            r = results[j["external_job_id"]]
            url = j["jd_url"]
            async with http_sem:
                try:
                    final_url, html = await fetcher.get_text(url)
                    r["final_url"] = final_url
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    if code in {404, 410}:
                        r["status"] = "CLOSED_404"
                        r["method"] = "STATIC_HTTP"
                        r["reason"] = f"HTTP {code}"
                        return
                    if code in {401, 403, 429}:
                        # Respect anti-bot / forbidden status — do NOT attempt to bypass anti-bot
                        r["status"] = "BLOCKED_ANTIBOT"
                        r["method"] = "STATIC_HTTP"
                        r["reason"] = f"HTTP {code}"
                        return
                    r["reason"] = f"HTTP {code}"
                    browser_queue.append(j)
                    return
                except Exception as exc:
                    r["reason"] = f"{exc.__class__.__name__}: {str(exc)[:120]}"
                    # Only queue for browser if not a DNS/SSRF error
                    if not isinstance(exc, (httpx.ConnectError,)):
                        browser_queue.append(j)
                    else:
                        r["status"] = "UNREACHABLE"
                        r["method"] = "STATIC_HTTP"
                    return

            # 1) Try schema.org JobPosting JSON-LD first (super clean even on SPA pages!)
            jsonld_jd = extract_jsonld_job_description(html)
            if jsonld_jd:
                verdict, reason = assess_jd_text(jsonld_jd, j["title"])
                if verdict == "OK":
                    r["status"] = "FETCHED_FULL"
                    r["method"] = "STATIC_JSONLD"
                    r["jd_raw_text"] = jsonld_jd
                    r["jd_length"] = len(jsonld_jd)
                    return

            # 2) Clean visible HTML text
            clean_html = html_to_clean_text(html, max_chars=40_000)
            verdict, reason = assess_jd_text(clean_html, j["title"])
            if verdict == "OK":
                # Check if URL redirected to generic /careers root (meaning job closed and redirected!)
                orig_path = urlparse(url).path.rstrip("/")
                fin_path = urlparse(final_url).path.rstrip("/")
                if (
                    len(orig_path.split("/")) >= 3
                    and fin_path.lower() in {"", "/careers", "/jobs", "/join", "/en/careers", "/en/jobs"}
                ):
                    r["status"] = "CLOSED_404"
                    r["method"] = "STATIC_HTTP"
                    r["reason"] = f"Redirected to generic careers root ({final_url})"
                    return

                r["status"] = "FETCHED_FULL"
                r["method"] = "STATIC_HTML"
                r["jd_raw_text"] = clean_html
                r["jd_length"] = len(clean_html)
                return

            if verdict == "ANTIBOT":
                r["status"] = "BLOCKED_ANTIBOT"
                r["method"] = "STATIC_HTTP"
                r["reason"] = reason
                return
            if verdict == "CLOSED":
                r["status"] = "CLOSED_404"
                r["method"] = "STATIC_HTTP"
                r["reason"] = reason
                return

            # Too short / SPA shell -> queue for Stage 3 agent-browser!
            # Except if it was on a LIVE ATS board that didn't contain this job -> double check via browser only if non-Ashby/Greenhouse/Lever
            det = detect_board_from_job_url(url)
            if det and det in board_live_ok:
                r["status"] = "CLOSED_404"
                r["method"] = f"ATS_BOARD_MISSING_{det[0]}"
                r["reason"] = f"Board {det[0]}/{det[1]} is live, but this job ID is no longer open"
                return

            r["reason"] = reason
            browser_queue.append(j)

        await asyncio.gather(*(_fetch_static(j) for j in pending_s2))
        s2_ok = sum(1 for r in results.values() if r["status"] == "FETCHED_FULL")
        logger.info(
            "Stage 2 complete in %.1fs: total fetched=%d | queued for agent-browser=%d",
            time.monotonic() - t0,
            s2_ok,
            len(browser_queue),
        )

        # Save checkpoint after Stage 2
        OUTPUT_PATH.write_text(json.dumps(list(results.values()), ensure_ascii=False))

        # ---- STAGE 3: agent-browser Headless Chromium for JS/SPA pages ----
        if browser.is_available and browser_queue:
            logger.info("Stage 3 (agent-browser SPA): rendering %d JS/SPA pages", len(browser_queue))
            done_b = 0

            async def _render_one(j: dict[str, Any]) -> None:
                nonlocal done_b
                r = results[j["external_job_id"]]
                rendered = await browser.render_page(j["jd_url"])
                done_b += 1
                if done_b % 10 == 0 or done_b == len(browser_queue):
                    logger.info("Stage 3 progress: %d/%d", done_b, len(browser_queue))
                if not rendered:
                    r["status"] = "FAILED_FETCH"
                    r["method"] = "AGENT_BROWSER"
                    r["reason"] = r["reason"] or "agent-browser returned empty/timeout"
                    return
                r["final_url"] = rendered.url
                orig_path = urlparse(j["jd_url"]).path.rstrip("/")
                fin_path = urlparse(rendered.url).path.rstrip("/")
                if (
                    len(orig_path.split("/")) >= 3
                    and fin_path.lower() in {"", "/careers", "/jobs", "/join", "/en/careers", "/en/jobs"}
                ):
                    r["status"] = "CLOSED_404"
                    r["method"] = "AGENT_BROWSER"
                    r["reason"] = f"Redirected to generic careers root ({rendered.url})"
                    return

                cleaned = clean_jd_text(rendered.text)
                verdict, reason = assess_jd_text(cleaned, j["title"])
                if verdict == "OK":
                    r["status"] = "FETCHED_FULL"
                    r["method"] = "AGENT_BROWSER_SPA"
                    r["jd_raw_text"] = cleaned
                    r["jd_length"] = len(cleaned)
                    r["reason"] = ""
                elif verdict == "CLOSED":
                    r["status"] = "CLOSED_404"
                    r["method"] = "AGENT_BROWSER"
                    r["reason"] = reason
                elif verdict == "ANTIBOT":
                    r["status"] = "BLOCKED_ANTIBOT"
                    r["method"] = "AGENT_BROWSER"
                    r["reason"] = reason
                else:
                    r["status"] = "FAILED_TOO_SHORT"
                    r["method"] = "AGENT_BROWSER"
                    r["reason"] = reason

            await asyncio.gather(*(_render_one(j) for j in browser_queue))

        # ---- STAGE 4: Sheet1 fallback for the 8 pre-verified Excel rows if live URL expired ----
        for j in jobs:
            r = results[j["external_job_id"]]
            if r["status"] != "FETCHED_FULL" and j.get("sheet1_jd"):
                cleaned = clean_jd_text(j["sheet1_jd"])
                if len(cleaned) >= 200:
                    r["status"] = "FETCHED_FULL"
                    r["method"] = "EXCEL_SHEET1_EXISTING"
                    r["jd_raw_text"] = cleaned
                    r["jd_length"] = len(cleaned)
                    r["reason"] = f"Live URL unavailable ({r['reason']}); used existing Sheet1 JD"

    final_list = list(results.values())
    OUTPUT_PATH.write_text(json.dumps(final_list, ensure_ascii=False))

    from collections import Counter
    st = Counter(r["status"] for r in final_list)
    mt = Counter(r["method"] for r in final_list if r["status"] == "FETCHED_FULL")
    print(f"\n=== DONE in {time.monotonic() - t0:.1f}s ({len(final_list)} jobs) ===")
    print("By status:", dict(st))
    print("Fetched by method:", dict(mt))


if __name__ == "__main__":
    asyncio.run(main())
