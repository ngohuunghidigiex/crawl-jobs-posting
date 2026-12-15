# TalentX Job Crawler — Handoff & Context Guide (2026-12-15)

> Tài liệu này chứa đầy đủ **context, kiến trúc crawler, hướng dẫn chạy lại trên máy mới, và toàn bộ gói migrate Prod (2026-12-15)** để bạn (hoặc AI agent trên máy khác) có thể clone repo về và tiếp tục ngay mà không mất ngữ cảnh.

---

## 1. Trạng thái hiện tại của Repo (`ngohuunghidigiex/crawl-jobs-posting`, branch `main`)

### Kiến trúc Multi-Layer Discovery đang hoạt động (7 lớp)
| Lớp | Công nghệ | Chức năng |
|---|---|---|
| **Layer 1 — Direct ATS** | Ashby, Greenhouse, Lever, Breezy, Workable | Crawl trực tiếp API/feed ATS (`$0`, chính xác nhất, full JD + `posted_date`) |
| **Layer 2A — Direct Career HTTP** | `httpx` + SSRF guard + `BeautifulSoup` | Fetch trực tiếp trang `/careers`, `/jobs` của công ty |
| **Layer 2B — Headless Browser (SPA)** | `vercel-labs/agent-browser` + Chromium (`app/crawlers/agent_browser.py`) | Render các trang tuyển dụng SPA / React / Next.js cần JavaScript |
| **Layer 2C — Markdown Fallback** | Jina Reader (`r.jina.ai`) | Fallback khi trang tuyển dụng chặn bot hoặc render phức tạp |
| **Layer 2D-1..4 — Parallel Multi-Search** | Tavily + Serper + Exa + SearXNG (`MULTI_SEARCH_PROVIDERS=true`) | Tìm song song job của công ty trên LinkedIn/Indeed/Wellfound/ATS ẩn rồi gộp & khử trùng |
| **Layer 2D-5 — VCodex Native Web Search** | `POST https://api.vcodex.ai/v1/responses` (`qwen/qwen3.8-flash` + `tools: [web_search, web_extractor]` + `X-VCodex-Cache: no-store`) | Khám phá và trích xuất web trực tiếp bằng Qwen qua VCodex (có retry 429/5xx) |
| **Hidden ATS Unlock** | `app/services/crawl_orchestrator.py` | Khi Layer 2 phát hiện link ATS ẩn (Ashby/Greenhouse/Lever/Workable/Recruitee), tự động chuyển sang crawl trực tiếp ATS API |

### Các commit chính
- `d6d8235`: Multi-layer discovery (`agent-browser` + Chromium trong `Dockerfile`, Jina Reader, parallel multi-search, hidden ATS unlock, chunked parallel LLM extraction & concurrent JD enrichment).
- `858c63e`: Tích hợp VCodex native `/v1/responses` (`web_search` + `web_extractor`, `qwen/qwen3.8-flash`, header `X-VCodex-Cache: no-store`).
- Commit hiện tại: Cập nhật `.env.example` (`MAX_JOB_AGE_DAYS=60`), bổ sung gói Prod migration `data/prod-migration-2026-12-15-jd-backfill/`, script crawl hàng loạt `scripts/`, và file `HANDOFF_CONTEXT.md` này.

---

## 2. Hướng dẫn cài đặt & chạy trên máy mới

### Bước 1: Clone repo & tạo `.env`
```bash
git clone git@github-digiex:ngohuunghidigiex/crawl-jobs-posting.git talentx-job-crawler
cd talentx-job-crawler
cp .env.example .env
```

Mở `.env` và điền các API key thật của bạn (**tuyệt đối không commit `.env` lên git**):
```env
CRAWLER_API_KEY=<shared-secret-voi-talentx-be>

# AI Provider (VCodex)
OPENAI_API_KEY=<vcodex-api-key>
OPENAI_BASE_URL=https://api.vcodex.ai/v1
OPENAI_MODEL=qwen/deepseek-v4.1-flash
AI_API_MODE=auto

# VCodex native web_search + web_extractor
VCODEX_WEB_SEARCH_ENABLED=true
VCODEX_WEB_SEARCH_MODEL=qwen/qwen3.8-flash

# Web Search Providers (chạy song song)
TAVILY_API_KEY=<tavily-api-key-moi-neu-key-cu-het-quota>
SERPER_API_KEY=<serper-api-key>
# Optional: EXA_API_KEY, JINA_API_KEY, SEARXNG_BASE_URL

# Giữ job còn active trong vòng 2 tháng (60 ngày)
MAX_JOB_AGE_DAYS=60
ALLOWED_WORK_TYPES=Remote,Hybrid
ONLY_TECH_ROLES=true
```

### Bước 2: Khởi động Docker stack (API + Postgres + Redis + ARQ Worker)
```bash
docker compose up -d --build
```
> **Lưu ý trên macOS (Docker Desktop):** Nếu terminal báo `exec: "docker-credential-desktop": executable file not found in $PATH`, thêm `/Applications/Docker.app/Contents/Resources/bin` vào `PATH` trước khi chạy `docker compose`.

### Bước 3: Kiểm tra service & test
```bash
# Kiểm tra /health (xác nhận đủ 7 lớp active)
curl -s http://127.0.0.1:8090/health | python3 -m json.tool

# Chạy unit tests & lint (trong virtualenv Python 3.12 hoặc trong container)
docker compose exec crawler-api pytest -v
docker compose exec crawler-api ruff check app tests
```
Mặc định các port local:
- Crawler API: `http://127.0.0.1:8090`
- Crawler Postgres: `localhost:5433` (`crawler/crawler`, db `talentx_crawler`)
- Crawler Redis: `localhost:6380`

---

## 3. Gói dữ liệu Prod Migration (`data/prod-migration-2026-12-15-jd-backfill/`)

Xuất phát từ file Google Sheets `20261811_TalentX_Leads_Master.xlsx` (**570 công ty / 570 job** đã migrate lên Prod trước đó nhưng thiếu `jd_raw_text`).

### Tổng hợp kết quả đã kiểm duyệt (Audit)
| Phần | Mô tả | Raw | Bị loại qua Audit | Sẵn sàng lên Prod |
|---|---|---:|---:|---:|
| **Phần A — Backfill JD cũ** | Kéo lại JD cho 570 job đã có trên Prod | 570 | 181 (`145 CLOSED_404` + `36` lỗi/chặn) | **389 FULL JD** (update `jd_raw_text`) |
| **Phần B — Crawl job MỚI (60 ngày, L1 + L2)** | Quét cả 570 công ty (`139` L1 ATS + `431` L2 non-ATS), lọc `Remote/Hybrid` + Tech, `MAX_JOB_AGE_DAYS=60` (`>= 2026-10-16`) | 555 | **-171** | **384 job mới** trên **177 công ty** |

Chi tiết 384 job mới:
- **Layer:** `LAYER1_ATS`: **104** | `LAYER2_UNLOCKED_ATS`: **24** (6 hidden ATS boards đã xác minh đúng công ty: `Hercules`, `Clarium`, `Decima International`, `LatchBio`, `Xpanner`, `Fundamental`) | `LAYER2_AI_SEARCH`: **256**
- **Work Type:** `Remote`: **227** | `Hybrid`: **157**
- **JD Completeness:** `FULL` (≥ 800 ký tự): **339** | `SNIPPET` (200–799 ký tự): **45** — 100% plain-text sạch, 0 raw HTML tag.
- **Confidence:** `HIGH`: **340** | `MEDIUM`: **44**

### Danh sách 9 file trong `data/prod-migration-2026-12-15-jd-backfill/`
1. `00_JD_BACKFILL_AUDIT_REPORT.md` — Báo cáo kiểm duyệt 570 job cũ.
2. `01_jd_backfill_details.csv` — Chi tiết trạng thái từng job trong 570 job.
3. `02_backfill_jd_raw_text_DRY_RUN.sql` — SQL chạy thử cập nhật 389 FULL JD (`ROLLBACK;`).
4. `03_backfill_jd_raw_text_APPLY.sql` — SQL chạy thật cập nhật 389 FULL JD (`COMMIT;`).
5. `04_TalentX_Leads_Jobs_With_JD.csv` — File CSV tổng hợp 570 job cũ đã gắn JD.
6. `05_NEW_JOBS_AUDIT_REPORT.md` — Báo cáo kiểm duyệt 384 job mới (L1 + L2, 60 ngày) và chi tiết 171 bản ghi bị loại.
7. `06_new_jobs_discovered.csv` — CSV đầy đủ 384 job mới kèm JD sạch.
8. `07_insert_new_crawled_jobs_DRY_RUN.sql` — SQL chạy thử insert 384 job mới (`ROLLBACK;`, idempotent, MySQL 8.4 safe).
9. `08_insert_new_crawled_jobs_APPLY.sql` — SQL chạy thật insert 384 job mới (`COMMIT;`, idempotent, MySQL 8.4 safe).

### Thứ tự chạy trên Prod MySQL 8.4 (sau khi kết nối VPN Pritunl)
```bash
# 1) Backfill 389 FULL JD cho 570 job cũ
mysql -h <PROD_RDS_HOST> -u <USER> -p <DB_NAME> < data/prod-migration-2026-12-15-jd-backfill/02_backfill_jd_raw_text_DRY_RUN.sql
# Kiểm tra output OK -> chạy APPLY:
mysql -h <PROD_RDS_HOST> -u <USER> -p <DB_NAME> < data/prod-migration-2026-12-15-jd-backfill/03_backfill_jd_raw_text_APPLY.sql

# 2) Insert 384 job mới (active <= 60 ngày, L1 + L2)
mysql -h <PROD_RDS_HOST> -u <USER> -p <DB_NAME> < data/prod-migration-2026-12-15-jd-backfill/07_insert_new_crawled_jobs_DRY_RUN.sql
# Kiểm tra companies_matched_in_prod & new_jobs_inserted -> chạy APPLY:
mysql -h <PROD_RDS_HOST> -u <USER> -p <DB_NAME> < data/prod-migration-2026-12-15-jd-backfill/08_insert_new_crawled_jobs_APPLY.sql
```
Cả 2 cặp SQL đều **idempotent** (tự bỏ qua nếu `external_job_id`, `jd_url` hoặc `(lead_id, LOWER(TRIM(title)))` đã tồn tại với `deleted = 0`) và tương thích hoàn toàn với giới hạn temporary table của **MySQL 8.4** (single-scan aggregation).

---

## 4. Scripts tái sử dụng (`scripts/`)

- `scripts/companies_570.json`: Danh sách 570 công ty verified leads (`company_id`, `company_name`, `domain`, `linkedin_url`).
- `scripts/crawl_570_jds.py`: Script crawl backfill JD cho một danh sách job URL cụ thể (dùng `httpx` + ATS API + `agent-browser` fallback cho SPA).
- `scripts/crawl_all_60d_l1_l2.py`: Script chạy batch crawl cả Layer 1 (ATS) + Layer 2 (Multi-Search + Hidden ATS Unlock + AI extraction) có hỗ trợ checkpoint resume (`/tmp/layer2_431_checkpoint.jsonl`) bên trong container `crawler-api`.

Ví dụ chạy lại batch crawl trong container trên máy mới:
```bash
docker cp scripts/companies_570.json talentx-job-crawler-crawler-api-1:/tmp/companies_570.json
docker cp scripts/crawl_all_60d_l1_l2.py talentx-job-crawler-crawler-api-1:/tmp/crawl_all_60d_l1_l2.py
docker compose exec crawler-api python /tmp/crawl_all_60d_l1_l2.py
```

---

## 5. Ghi chú vận hành & Bài học quan trọng (Operational Notes)

1. **Tavily Free-Tier Quota (`HTTP 432`):** Khi quét hàng loạt 431 công ty ở Layer 2, key Tavily cũ đã chạm hạn mức free quanh công ty thứ ~360/431. Serper đã tự động gánh ~70 công ty còn lại. Trước khi chạy batch mới, nên thay `TAVILY_API_KEY` mới hoặc nâng gói Tavily.
2. **Kiểm soát Entity Matching cho Hidden ATS Unlock:** Khi Layer 2 phát hiện ATS board mới (ví dụ `ashbyhq.com/spade` hay `greenhouse.io/alpaca`), cần đối chiếu nội dung JD / domain với công ty gốc trong danh sách để tránh trùng tên công ty khác (đã lọc ra 11 board nhầm tên trong đợt audit 2026-12-15).
3. **Lọc chất lượng trước khi đưa lên Prod:** Luôn kiểm tra:
   - Không có `Cloudflare Ray ID` / `Performing security verification` / `unsupported browser`.
   - Không có job đã đóng (`Sorry, this job was removed`, `no longer accepting`, `APPLY to similar jobs`, `Inactive`).
   - Không lấy URL trang danh bạ / search (`linkedin.com/in/`, `simplyhired`, `landed.jobs/companies/`, `/careers` index page chung).
   - Lọc ngày đăng cũ hơn 60 ngày kể cả khi `posted_date` là `NULL` nhưng trong nội dung JD ghi `3–8 months ago`, `78 weeks ago`, `2023/2025`.
   - Strip toàn bộ HTML tag (từ Greenhouse API) thành plain text sạch.
4. **Cảnh báo bảo mật:** Không bao giờ chạy SQL trực tiếp lên Prod RDS nếu chưa chạy `DRY_RUN.sql` và kiểm tra kết quả; không commit `.env` hay API key thật vào git.

---

## 6. Prompt Context nhanh để tiếp tục với AI Agent trên máy mới

Bạn có thể copy đoạn sau gửi cho AI Agent sau khi mở repo này trên máy mới:

```text
Hãy đọc file HANDOFF_CONTEXT.md trong repo talentx-job-crawler này để nắm toàn bộ ngữ cảnh.
Tóm tắt:
- Repo crawler đã tích hợp đủ 7 lớp (Direct ATS, HTTP, agent-browser Chromium, Jina Reader, Parallel Multi-Search Tavily+Serper+Exa, VCodex native /v1/responses qwen/qwen3.8-flash, Hidden ATS Unlock) với MAX_JOB_AGE_DAYS=60.
- Gói migrate Prod ngày 2026-12-15 nằm tại data/prod-migration-2026-12-15-jd-backfill/ gồm:
  + 00..04: Backfill 389 FULL JD cho 570 job cũ.
  + 05..08: Insert 384 job mới (active <= 60 ngày, Layer 1 + Layer 2, đã audit sạch từ 555 raw hits).
- Lưu ý: KHÔNG commit .env, KHÔNG tự ý chạy APPLY.sql lên Prod khi chưa xác nhận.
Bây giờ hãy giúp tôi: <nhập yêu cầu tiếp theo của bạn>
```
