# TalentX Public Jobs — JD Backfill Audit Report

- **Generated at (UTC):** `2026-12-15 07:32:19Z`
- **Source spreadsheet:** `20261811_TalentX_Leads_Master.xlsx` (tab `Jobs`, matched 1:1 with `prod-migration-2026-12-10/03_migrate_verified_leads_APPLY.sql`)
- **Total migrated jobs audited:** **570**
- **Verified FULL JDs ready for Prod backfill:** **389** (**68.2%** of total; **91.5%** of non-closed jobs)
- **JD length stats:** min `220` chars · median `3915` chars · max `26522` chars

## 1. Summary by Crawl Status

| Status | Count | Share | Meaning |
|---|---:|---:|---|
| `FETCHED_FULL` | **389** | 68.2% | Clean, verified role-specific JD included in `DRY_RUN.sql` & `APPLY.sql` |
| `CLOSED_404` | **145** | 25.4% | Confirmed closed/expired/404/redirected to generic board (excluded from SQL) |
| `BLOCKED_ANTIBOT` | **12** | 2.1% | Returned HTTP 403/429 or anti-bot wall (excluded; not bypassed) |
| `FAILED_TOO_SHORT` | **11** | 1.9% | Rendered page had <220 chars of text (likely expired SPA shell) |
| `FAILED_GENERIC_PAGE` | **4** | 0.7% | Generic company/careers page without role-specific JD (excluded) |
| `UNREACHABLE` | **4** | 0.7% | Host connection failure (e.g. `massive.com` TLS/connect) |
| `BLOCKED_LOGIN` | **3** | 0.5% | LinkedIn login wall (`linkedin.com`) |
| `FAILED_FETCH` | **2** | 0.4% | Connection timeout (`appone.com`) |

## 2. Verified FULL JDs by Crawl Layer

| Crawl Method | Jobs Fetched |
|---|---:|
| `STATIC_HTML` | **130** |
| `STATIC_JSONLD` | **117** |
| `ATS_API_ASHBY` | **110** |
| `ATS_API_GREENHOUSE` | **15** |
| `AGENT_BROWSER_SPA` | **12** |
| `ATS_API_LEVER` | **4** |
| `EXCEL_SHEET1_EXISTING` | **1** |

## 3. Non-Closed Jobs Needing Manual Follow-Up (36 jobs)

| Job ID | Company | Title | Status | Reason | URL |
|---|---|---|---|---|---|
| `C-0007-01` | Added Innovation | Senior Software Engineer | `BLOCKED_ANTIBOT` | HTTP 403 | https://jobs.gusto.com/postings/added-innovation-senior-software-engineer-6ee99e3f-6e25-414f-a5c7-7e49813e9e0c |
| `C-0007-02` | Added Innovation | Software Engineer | `BLOCKED_ANTIBOT` | HTTP 403 | https://jobs.gusto.com/postings/added-innovation-software-engineer-2a5002a1-c822-4167-b68e-a6392e37deb5 |
| `C-0007-03` | Added Innovation | Business Analyst | `BLOCKED_ANTIBOT` | HTTP 403 | https://jobs.gusto.com/postings/added-innovation-business-analyst-0e3a438d-32c4-48ae-9628-43ae9ed8c2d7 |
| `C-0066-01` | CVector | Principal Software Engineer - Full Stack | `BLOCKED_ANTIBOT` | HTTP 429 | https://www.metaintro.com/job/principal-software-engineer-full-stack-at-cvector-88e4df02-a7fc-5d5d-a004-776a1f4e9e3c |
| `C-0066-02` | CVector | Principal Software Engineer - Backend & AI Infra | `BLOCKED_ANTIBOT` | HTTP 429 | https://www.metaintro.com/job/principal-software-engineer-backend-and-ai-infra-at-cvector-32f7e4e2-8ded-53f9-a7f7-32b293ea5861 |
| `C-0067-01` | DAn Solutions | Full Stack Developer (Hybrid) | `BLOCKED_ANTIBOT` | HTTP 429 | https://www.metaintro.com/job/full-stack-developer-hybrid-at-dan-solutions-b44b54b6-cfcc-5f22-b057-f570f014d7ae |
| `C-0067-02` | DAn Solutions | Senior Software Test Engineer (Hybrid) | `BLOCKED_ANTIBOT` | HTTP 429 | https://www.metaintro.com/job/senior-software-test-engineer-hybrid-at-dan-solutions-c14bd36a-d367-55d1-bb23-22000fc88a12 |
| `C-0067-03` | DAn Solutions | Senior Information Systems Security Officer (ISSO) | `BLOCKED_ANTIBOT` | HTTP 429 | https://www.metaintro.com/job/senior-information-systems-security-officer-isso-at-dan-solutions-164bed6a-8645-5b1e-8eb8-46659a574db4 |
| `C-0069-01` | Datacurve | Software Engineer | `FAILED_GENERIC_PAGE` | URL returned generic company/careers/app shell without role-specific JD | https://datacurve.ai/careers/software-engineer |
| `C-0069-02` | Datacurve | Research Engineer | `FAILED_GENERIC_PAGE` | URL returned generic company/careers/app shell without role-specific JD | https://datacurve.ai/careers/research-engineer |
| `C-0109-01` | Goodshuffle | Staff Software Engineer | `BLOCKED_ANTIBOT` | HTTP 403 | https://pro.goodshuffle.com/careers/?gh_jid=4700674006 |
| `C-0114-01` | Holly | Senior Software Engineer, Product | `FAILED_TOO_SHORT` | extracted text too short (195 chars) | https://ats.rippling.com/holly/jobs/f2d8fe27-0e65-426c-8c3d-3bc4ceb02d45 |
| `C-0127-01` | J-Mack | Artificial Intelligence (AI) Engineer (Senior) | `FAILED_TOO_SHORT` | extracted text too short (168 chars) | https://apply.workable.com/j/B4F7AE56DF |
| `C-0127-02` | J-Mack | Database Architect/Administrator (Senior - Remote) | `FAILED_TOO_SHORT` | extracted text too short (168 chars) | https://apply.workable.com/j/1FAC67237D |
| `C-0144-01` | Leidos | Software Engineer | `BLOCKED_ANTIBOT` | HTTP 429 | https://leidos.wd5.myworkdayjobs.com/External/job/Tewksbury-MA/Software-Engineer_R-00193656-1 |
| `C-0150-01` | Makeswift | Senior Software Engineer - Makeswift Standalone | `FAILED_TOO_SHORT` | extracted text too short (58 chars) | https://bigcommerce.wd12.myworkdayjobs.com/en-US/Commerce/job/Senior-Software-Engineer---Full-stack-Typescript_JR102469 |
| `C-0152-01` | Massive | Go Engineer - Market Data | `UNREACHABLE` | ConnectError:  | https://massive.com/careers/position/market-data-engineer |
| `C-0152-03` | Massive | Rust Engineer - Foundational Platform | `UNREACHABLE` | ConnectError:  | https://massive.com/careers/position/rust-engineer-platform |
| `C-0152-04` | Massive | Software Engineer, Streaming SQL | `UNREACHABLE` | ConnectError:  | https://massive.com/careers/position/software-engineer-streaming-sql |
| `C-0152-05` | Massive | Developer Support Engineer, AI - APAC | `UNREACHABLE` | ConnectError:  | https://massive.com/careers/position/developer-support-engineer-ai-apac |
| `C-0166-01` | mogul | Senior Software Engineer | `BLOCKED_LOGIN` | Login-walled host (linkedin.com) | https://www.linkedin.com/jobs/view/4464642298 |
| `C-0170-01` | MRSL Real-Time Systems Laboratory | Software Engineer (Active Clearance Required) | `FAILED_FETCH` | ConnectTimeout:  | https://www2.appone.com/Search/Search.aspx?ServerVar=mrsl.appone.com |
| `C-0170-02` | MRSL Real-Time Systems Laboratory | DSP Engineer | `FAILED_FETCH` | ConnectTimeout:  | https://www2.appone.com/Search/Search.aspx?ServerVar=mrsl.appone.com |
| `C-0280-01` | TrueMile.AI | Founding Full-Stack Engineer | `FAILED_GENERIC_PAGE` | URL returned generic company/careers/app shell without role-specific JD | https://truemile.ai/#careers |
| `C-0280-02` | TrueMile.AI | Founding Forward Deployed Engineer / Integrations | `FAILED_GENERIC_PAGE` | URL returned generic company/careers/app shell without role-specific JD | https://truemile.ai/#careers |
| `C-0285-01` | Unit | Software Engineer, Full Stack | `FAILED_TOO_SHORT` | extracted text too short (96 chars) | https://getunit.com/careers/software-engineer-full-stack |
| `C-0285-02` | Unit | Software Engineer, Backend | `FAILED_TOO_SHORT` | extracted text too short (96 chars) | https://getunit.com/careers/software-engineer-backend |
| `C-0296-01` | Whitespace | Software Engineer | `FAILED_TOO_SHORT` | extracted text too short (168 chars) | https://apply.workable.com/j/318D82C299 |
| `C-0296-02` | Whitespace | DevSecOps Engineer | `FAILED_TOO_SHORT` | extracted text too short (168 chars) | https://apply.workable.com/j/F0F20D109F |
| `C-0296-03` | Whitespace | Data Scientist | `FAILED_TOO_SHORT` | extracted text too short (168 chars) | https://apply.workable.com/j/A51EBA80B0 |
| `C-0546-01` | Chamelio | Senior DevSecOps Engineer | `BLOCKED_ANTIBOT` | HTTP 403 | https://alion.io/job/chamelio-senior-devsecops-engineer |
| `C-0552-01` | Opine | Senior+ Security Engineer | `BLOCKED_ANTIBOT` | HTTP 403 | https://relomote.com/jobs/senior-security-engineer-194995716 |
| `C-0554-01` | Passage Health | Senior Software Engineer | `BLOCKED_LOGIN` | Login-walled host (linkedin.com) | https://www.linkedin.com/jobs/view/senior-software-engineer-at-passage-health-4405415429 |
| `C-0557-01` | Fluency | Principal Software Engineer, DSP Integrations | `BLOCKED_LOGIN` | Login-walled host (linkedin.com) | https://www.linkedin.com/jobs/view/principal-software-engineer-dsp-integrations-at-fluency-4426518505 |
| `C-0560-01` | Opti | Senior DevOps Engineer | `FAILED_TOO_SHORT` | extracted text too short (28 chars) | https://www.opti.ai/careers/senior-devops-engineer |
| `C-0567-04` | Stacklok | Senior Forward Deployed Engineer - Kubernetes | `FAILED_TOO_SHORT` | extracted text too short (90 chars) | https://remote.io/remote-jobs/customer-service/senior-forward-deployed-engineer-kubernetes-at-stacklok-2091570 |

## 4. Confirmed Closed / Expired Jobs (145 jobs — NOT updated)

Full list is available in `01_jd_backfill_details.csv` (filter `status = CLOSED_404`). Consider reviewing these in Prod if you want to mark closed postings as `job_status = 'CLOSED'`.

## 5. Safe Production Execution Steps

1. **Backup** `public_job` (or RDS snapshot) before applying.
2. Run **`02_backfill_jd_raw_text_DRY_RUN.sql`** first — verify `matched_in_prod`, `eligible_empty_jd`, and `rows_updated` in the summary output (transaction ends with `ROLLBACK;`).
3. Run **`03_backfill_jd_raw_text_APPLY.sql`** — commits `jd_raw_text` ONLY on rows where `deleted = 0 AND (jd_raw_text IS NULL OR TRIM(jd_raw_text) = '')`.
4. *(Optional)* Trigger AI JD Extraction on updated jobs (`extraction_status = 'NONE'`) to populate `jd_structured_json`, `skills_json`, `expert_position`, and `seniority`.
