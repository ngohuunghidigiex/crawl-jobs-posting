# TalentX Job Crawler (`crawl-jobs-posting`)

Standalone background job-posting crawler service for **TalentX**. Keeps long-running crawling, 8 Direct ATS JSON connectors, and AI career-page / multi-platform extraction isolated in its own repository and PostgreSQL database, exposing a **CSV-equivalent REST API** (plus drop-in `.csv` export) for TalentX to pull deduplicated Remote/Hybrid Tech job postings.

## Key Capabilities

1. **Strict Company Deduplication (`POST /api/v1/companies/sync`, `DELETE /api/v1/companies/{company_id}`)**
   - Accepts `(company_id, company_name, website, linkedin_url, apollo_account_id?, apollo_organization_id?)`.
   - Canonicalizes `canonical_domain` (excluding generic/social/ATS hosts) and `linkedin_slug` so duplicate TalentX leads pointing to the same company are crawled **once** while preserving exact `company_id` mappings.
2. **2-Layer Hybrid Crawling**
   - **Layer 1 — 8 Direct Public ATS JSON APIs (`$0` AI cost)**: auto-detects and pulls structured JDs directly from **Greenhouse**, **Lever**, **Ashby**, **Workable**, **SmartRecruiters**, **Breezy HR**, **Recruitee**, and **Pinpoint** (via homepage, `/careers`, `/jobs`, `jobs.<domain>`, `careers.<domain>`, or direct ATS URLs).
   - **Layer 2 — Dual-Mode AI Discovery & Extraction (`VCodex` or `OpenAI`)**:
     - **VCodex / OpenAI-compatible (`/v1/chat/completions`, default `qwen/deepseek-v4.1-flash`)**: SSRF-guarded `WebDiscoveryClient` crawls official `/careers`, `/jobs`, `jobs.*`, `careers.*`, tech category pages, and detail JDs (plus optional `TAVILY_API_KEY` or `SERPER_API_KEY` multi-platform search for LinkedIn/Indeed/Wellfound), enforces hard URL allowlist verification against hallucinations, retries transient `429/5xx` with exponential backoff, and only consumes `DAILY_AI_SEARCH_CAP` when an LLM call actually fires.
     - **OpenAI Responses API (`/v1/responses` + `web_search`)**: automatically activates when `OPENAI_BASE_URL` points to `api.openai.com`.
3. **5-Way Concurrency & GMT+7 Nightly Automation (350–500+ leads/night)**
   - Crawls up to `CRAWL_CONCURRENCY=5` companies concurrently per batch with isolated short DB transactions, atomic batch counters, HTTP connection pooling, and hard `PER_COMPANY_TIMEOUT_SECONDS=120`.
   - Built-in ARQ worker cron checks every 30 minutes (`minute={0,30}`) inside `01:00–06:00 Asia/Ho_Chi_Minh` (`SCHEDULED_CRAWL_BATCH_SIZE=50`, Redis single-flight lock, `DAILY_AI_SEARCH_CAP=400` resetting at local midnight, and automatic startup recovery of any interrupted `RUNNING` batches).
4. **Tech ICP + Remote/Hybrid Filter & 3-Tier Cross-Platform Job Dedup**
   - Filters for Tech/Engineering/AI/Data/QA/DevOps/Product roles and `Remote`/`Hybrid` (`ALLOWED_WORK_TYPES=Remote,Hybrid`).
   - 3-tier dedup (`native_id / canonical_url` → `normalized_title` within 30d → JD Jaccard similarity `>= 0.80`) preserving stable `job_id`s (`cw-...`) and prioritizing `ATS FULL > Web FULL > Snippet`.
   - Auto-closes stale jobs missing across consecutive authoritative ATS runs.
5. **CSV-Equivalent Pull API (`GET /api/v1/jobs` & `GET /api/v1/jobs/export.csv`)**
   - Incremental cursor pagination (`updated_since` + `cursor`) returning all 11 TalentX CSV fields plus `first_seen_at`, `posted_date`, `job_status`, and `company_match_confidence`.
   - `GET /api/v1/jobs/export.csv` outputs a drop-in `.csv` directly compatible with TalentX Admin's **Import Jobs CSV** drawer.

---

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and fill in your credentials (always set strong `CRAWLER_API_KEY` and `POSTGRES_PASSWORD` on a VPS!):
   ```bash
   cp .env.example .env
   ```
   Key variables in `.env`:
   ```dotenv
   CRAWLER_API_KEY=your-strong-shared-secret
   POSTGRES_PASSWORD=your-strong-db-password
   OPENAI_API_KEY=your-vcodex-or-openai-key
   OPENAI_BASE_URL=https://api.vcodex.ai/v1
   OPENAI_MODEL=qwen/deepseek-v4.1-flash
   ```
2. Start PostgreSQL 16, Redis 7, FastAPI API (`127.0.0.1:8090`), and the ARQ background worker:
   ```bash
   docker compose up -d --build
   ```
3. Verify health & active schedule config:
   ```bash
   curl http://127.0.0.1:8090/health
   ```
   Interactive OpenAPI docs: `http://127.0.0.1:8090/docs`

> **Production VPS Security Checklist:**
> - PostgreSQL (`5433`), Redis (`6380`), and `crawler-api` (`8090`) bind to `127.0.0.1` by default — put `crawler-api` behind TLS reverse proxy (Nginx/Caddy/ALB) or a private VPC security group restricted to TalentX BE's IP.
> - Rotate `CRAWLER_API_KEY` and `POSTGRES_PASSWORD` from the dev defaults before going live.

---

## API Usage Example

### 1. Sync companies from TalentX
```bash
curl -X POST http://127.0.0.1:8090/api/v1/companies/sync \
  -H "X-API-Key: <CRAWLER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "companies": [
      {
        "company_id": "016e31d3-be28-4b43-b2f6-47a033da383e",
        "apollo_account_id": "6b0fdd80819ed6000cd5c7a0",
        "company_name": "PostHog",
        "website": "https://posthog.com",
        "linkedin_url": "https://www.linkedin.com/company/posthog"
      }
    ]
  }'
```

### 2. Trigger background crawl
```bash
curl -X POST http://127.0.0.1:8090/api/v1/crawl/trigger \
  -H "X-API-Key: <CRAWLER_API_KEY>" \
  -H "Content-Type: application/json" \
  -d '{
    "company_ids": ["016e31d3-be28-4b43-b2f6-47a033da383e"],
    "mode": "ATS_FIRST",
    "force": true
  }'
```

### 3. Check batch progress
```bash
curl http://127.0.0.1:8090/api/v1/crawl/batches/<BATCH_ID> \
  -H "X-API-Key: <CRAWLER_API_KEY>"
```

### 4. Pull jobs (JSON or CSV)
```bash
# JSON (incremental cursor pull for TalentX BE, includes first_seen_at)
curl "http://127.0.0.1:8090/api/v1/jobs?status=OPEN&min_confidence=HIGH" \
  -H "X-API-Key: <CRAWLER_API_KEY>"

# Direct CSV download compatible with TalentX Import Jobs CSV
curl "http://127.0.0.1:8090/api/v1/jobs/export.csv?status=OPEN" \
  -H "X-API-Key: <CRAWLER_API_KEY>" \
  -o crawled-jobs.csv
```

### 5. Delete a company mapping (cleanup)
```bash
curl -X DELETE http://127.0.0.1:8090/api/v1/companies/<COMPANY_ID> \
  -H "X-API-Key: <CRAWLER_API_KEY>"
```

---

## Production Deployment (Private VPC Only)

> **Never expose this service through a public ALB or Cloudflare.** Keep it strictly inside the private VPC reachable only by TalentX BE.

1. **Network & Binding**:
   - Set `APP_BIND_HOST=<ec2-private-ip>` in `.env` (default `127.0.0.1` is for single-host local dev; BE containers on separate EC2 hosts cannot reach `127.0.0.1`).
   - Attach a Security Group allowing inbound TCP `8090` **only** from TalentX BE Security Group(s).
   - Point TalentX BE `JOB_CRAWLER_BASE_URL` to the private IP / internal DNS (e.g. `http://job-crawler.internal:8090`).
2. **Secrets & Tagging**:
   - Store `CRAWLER_API_KEY` / `JOB_CRAWLER_API_KEY`, `POSTGRES_PASSWORD`, and `OPENAI_API_KEY` in AWS Secrets Manager (`talentx/{env}/env`).
   - Tag all AWS resources with `Project=talentx` (matching `talentx-infra` conventions).
3. **Monitoring & Backups**:
   - Configure daily `pg_dump` backups for `talentx_crawler` Postgres volume.
   - Add a Grafana / uptime alert polling `GET /health` every 60s (alert when HTTP != 200 or `status != "ok"`).
4. **LLM Provider & Marketing Approval**:
   - `AUTO_FEATURE_REMOTE_TECH` defaults to `false` (Marketing controls `featured` manually unless explicitly opted in).
   - Set `OPENAI_BASE_URL=https://api.openai.com/v1` + approved OpenAI model (or approved VCodex endpoint) per product sign-off.

---

## Local Development & Tests

```bash
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
pytest -v
ruff check app tests
```
