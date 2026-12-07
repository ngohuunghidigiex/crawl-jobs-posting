# TalentX Job Crawler (`talentx-job-crawler`)

Standalone background job-posting crawler service for **TalentX**. It keeps long-running crawling, Direct ATS discovery, and OpenAI Web Search isolated in its own repository and PostgreSQL database, then exposes a clean **CSV-equivalent REST API** (plus direct `.csv` export) for TalentX to pull deduplicated job postings.

## Key Capabilities

1. **Strict Company Deduplication (`POST /api/v1/companies/sync`)**
   - Takes `(company_id, company_name, website, linkedin_url, apollo_account_id?, apollo_organization_id?)`.
   - Canonicalizes `canonical_domain` (excluding generic/social hosts) and `linkedin_slug` so duplicate leads pointing to the same company are crawled **once** while retaining exact `company_id` mappings.
2. **2-Layer Hybrid Crawling**
   - **Layer 1 — Direct ATS JSON APIs (\$0)**: auto-detects and pulls full JDs directly from **Greenhouse**, **Lever**, **Ashby**, **Workable**, and **SmartRecruiters**.
   - **Layer 2 — OpenAI Responses API (`web_search`)**: multi-platform fallback (company careers pages, LinkedIn, Indeed, Wellfound, Glassdoor, Workday) with strict JSON schema, entity confidence verification (`HIGH`/`MEDIUM`/`LOW`), and SSRF-safe full-JD enrichment.
3. **Tech ICP + Remote/Hybrid Filter & 3-Tier Cross-Platform Job Dedup**
   - Default filter: **Tech/AI/Data/QA/DevOps/Product** roles + **Remote / Hybrid** (`ALLOWED_WORK_TYPES=Remote,Hybrid`).
   - 3-tier dedup (`native_id / canonical_url` → `normalized_title` within 30d → JD text Jaccard similarity `>= 0.80`) preserving stable `job_id`s (`cw-...`) and prioritizing `ATS FULL > Web FULL > Snippet`.
   - Auto-closes stale jobs missing across consecutive crawls.
4. **CSV-Equivalent Pull API (`GET /api/v1/jobs` & `GET /api/v1/jobs/export.csv`)**
   - Incremental cursor pagination (`updated_since` + `cursor`) returning all 11 fields matching TalentX's `PublicJobCsvImportService`.
   - `GET /api/v1/jobs/export.csv` exports a drop-in `.csv` file directly uploadable into TalentX Admin's **Import Jobs CSV** drawer today.

---

## Quick Start (Docker Compose)

1. Fill in `OPENAI_API_KEY` (and set a strong `CRAWLER_API_KEY`) inside `.env`:
   ```dotenv
   OPENAI_API_KEY=sk-...
   CRAWLER_API_KEY=your-shared-secret
   ```
2. Start PostgreSQL 16, Redis 7, FastAPI API (`:8090`), and the ARQ background worker:
   ```bash
   docker compose up -d --build
   ```
3. Verify health:
   ```bash
   curl http://localhost:8090/health
   ```
   Interactive OpenAPI docs: http://localhost:8090/docs

---

## API Usage Example

### 1. Sync companies from TalentX
```bash
curl -X POST http://localhost:8090/api/v1/companies/sync \
  -H "X-API-Key: tx-crawler-dev-local-key-change-in-prod" \
  -H "Content-Type: application/json" \
  -d '{
    "companies": [
      {
        "company_id": "016e31d3-be28-4b43-b2f6-47a033da383e",
        "apollo_account_id": "6b0fdd80819ed6000cd5c7a0",
        "company_name": "Stripe",
        "website": "https://stripe.com",
        "linkedin_url": "https://www.linkedin.com/company/stripe"
      }
    ]
  }'
```

### 2. Trigger background crawl
```bash
curl -X POST http://localhost:8090/api/v1/crawl/trigger \
  -H "X-API-Key: tx-crawler-dev-local-key-change-in-prod" \
  -H "Content-Type: application/json" \
  -d '{
    "company_ids": ["016e31d3-be28-4b43-b2f6-47a033da383e"],
    "mode": "ATS_FIRST",
    "force": true
  }'
```

### 3. Check batch progress
```bash
curl http://localhost:8090/api/v1/crawl/batches/<BATCH_ID> \
  -H "X-API-Key: tx-crawler-dev-local-key-change-in-prod"
```

### 4. Pull jobs (JSON or CSV)
```bash
# JSON (incremental cursor pull for TalentX BE)
curl "http://localhost:8090/api/v1/jobs?status=OPEN&min_confidence=HIGH" \
  -H "X-API-Key: tx-crawler-dev-local-key-change-in-prod"

# Direct CSV download compatible with TalentX Import Jobs CSV
curl "http://localhost:8090/api/v1/jobs/export.csv?status=OPEN" \
  -H "X-API-Key: tx-crawler-dev-local-key-change-in-prod" \
  -o crawled-jobs.csv
```

---

## Local Development & Tests

```bash
uv venv --python 3.12 .venv
source .venv/bin/activate
uv pip install -e ".[dev]"
pytest -v
ruff check app tests
```
