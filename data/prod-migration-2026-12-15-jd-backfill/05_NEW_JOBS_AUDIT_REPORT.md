# TalentX — New Jobs Discovery Audit Report (Layer 1 + Layer 2, Active ≤ 60 Days)

- **Generated (UTC):** `2026-12-15 08:57:23Z`
- **Target Scope:** Toàn bộ **570 công ty** đã migrate từ `20261811_TalentX_Leads_Master.xlsx` (`MAX_JOB_AGE_DAYS = 60`, giữ các job active từ `2026-10-16` đến `2026-12-15`).
- **Scope Filter:** Tech / Engineering / AI / Data / Product / Security / DevOps roles với hình thức **Remote** hoặc **Hybrid**, đã loại trùng hoàn toàn với **570 job hiện có trên Prod**.

---

## 1. Tổng quan kết quả Crawl & Quality Audit

| Chỉ số | Số lượng | Ghi chú |
|---|---:|---|
| Tổng số công ty quét | **570** | `139` công ty có Direct ATS (Layer 1) + `431` công ty non-ATS (Layer 2) |
| Trạng thái Layer 2 (431 công ty) | **419 OK / 12 Timeout** | 97.2% hoàn thành; Tavily chạm hạn mức free (`HTTP 432`) ở công ty ~360/431, Serper tự động gánh phần còn lại |
| Tổng job mới thu được (Raw, đã dedup 570 job cũ) | **555** | Gồm `105` Layer 1 ATS + `68` Layer 2 Unlocked ATS + `382` Layer 2 AI Search |
| **Bị loại qua Quality Audit** | **-171** | Loại triệt để nhầm công ty, job đã đóng, quá hạn >60 ngày, Cloudflare wall, trang directory/search |
| **Tổng job mới SẠCH sẵn sàng migrate lên Prod** | **384** | Trải rộng trên **177 công ty**, 100% plain-text sạch (0 raw HTML tag) |

---

## 2. Phân bổ chi tiết tập dữ liệu sạch (384 jobs)

### Theo lớp Crawl (Crawl Layer)
| Crawl Layer | Số job sạch | Tỷ lệ | Mô tả |
|---|---:|---:|---|
| `LAYER1_ATS` | **104** | 27.1% | Crawl trực tiếp API của Ashby, Greenhouse, Lever, Breezy, Workable |
| `LAYER2_UNLOCKED_ATS` | **24** | 6.2% | 6 ATS board ẩn được Layer 2 phát hiện và xác minh đúng 100% công ty |
| `LAYER2_AI_SEARCH` | **256** | 66.7% | Crawl đa lớp (Serper + Tavily + Jina Reader + Qwen/VCodex extraction) đã xác minh đúng công ty |

### Theo Work Type, JD Completeness & Confidence
| Phân loại | Nhóm | Số job | Tỷ lệ |
|---|---|---:|---:|
| Work Type | `Remote` | **227** | 59.1% |
| Work Type | `Hybrid` | **157** | 40.9% |
| JD Completeness | `FULL` (≥ 800 ký tự) | **339** | 88.3% |
| JD Completeness | `SNIPPET` (200–799 ký tự) | **45** | 11.7% |
| Confidence | `HIGH` | **340** | 88.5% |
| Confidence | `MEDIUM` | **44** | 11.5% |

### 6 Hidden ATS Boards được Layer 2 mở khóa & xác minh chính xác
- `C-0113` **Hercules** → `ASHBY` (**1** jobs)
- `C-0336` **Clarium** → `ASHBY` (**1** jobs)
- `C-0356` **Decima International** → `GREENHOUSE` (**2** jobs)
- `C-0417` **LatchBio** → `ASHBY` (**15** jobs)
- `C-0495` **Xpanner** → `GREENHOUSE` (**1** jobs)
- `C-0543` **Fundamental** → `ASHBY` (**4** jobs)

---

## 3. Chi tiết 171 bản ghi bị loại trong Quality Audit

| Lý do loại | Số lượng | Giải thích |
|---|---:|---|
| `non_job_directory_or_search_url` | **47** | URL trang danh bạ công ty / trang search / profile cá nhân / mạng xã hội (LinkedIn `/in/`, SimplyHired, Landed, Haystack `/companies/`, Facebook, Instagram, Reddit, ClearanceJobs search) |
| `wrong_company_unlocked_ats` | **44** | Unlocked ATS board thuộc công ty khác trùng tên (Stack AV, Alpaca, Massive Rocket, Matter Labs, Laminar, Spade Fintech, Verra Mobility, Homebase HR, Oak Security, Smartly.io, Superside) |
| `closed_inactive_or_bot_wall` | **27** | Job đã đóng / hết hạn / bị xóa (`Sorry, this job was removed`, `no longer accepting`, `APPLY to similar jobs`, `Inactive`) hoặc bị tường Cloudflare / unsupported browser |
| `entity_mismatch_no_company_mention` | **20** | Không xác minh được tên công ty hay domain trong cả URL lẫn nội dung JD (nguy cơ nhầm công ty trên aggregator) |
| `generic_careers_index_page` | **14** | Trang chủ `/careers` hoặc `/jobs` chung chung (chỉ liệt kê danh sách, không phải JD chi tiết của từng vị trí) |
| `stale_date_in_jd_over_60d` | **10** | Bài đăng cũ hơn 60 ngày được phát hiện ngay trong nội dung JD (`3–8 months ago`, `78 weeks ago`, `2023/2025`) |
| `onsite_only_not_remote_or_hybrid` | **3** | Job chỉ ghi nhận `On-site` thuần (không có Remote/Hybrid) |
| `duplicate_of_existing_570` | **2** | Trùng URL hoặc `(company, title)` với 570 job đã migrate trước đó |
| `raw_pdf_binary` | **2** | URL trả về raw binary `%PDF-1.4` không phải plain text JD |
| `wrong_company_l1_ats` | **1** | Layer 1 ATS trùng sang công ty khác (`Merantix AI Campus` → `Unframe`) |
| `entity_mismatch_wrong_company` | **1** | Aggregator gắn sai tên công ty (`Candid` dưới `DataDotOrg`) |

---

## 4. Top 20 công ty có nhiều job mới nhất

| Company ID | Công ty | Layer | Số job mới |
|---|---|---|---:|
| `C-0417` | LatchBio | `LAYER2_UNLOCKED_ATS` | **15** |
| `C-0038` | Beacon AI | `LAYER1_ATS` | **11** |
| `C-0185` | Ontrac Solutions | `LAYER1_ATS` | **10** |
| `C-0485` | Quadric | `LAYER1_ATS` | **9** |
| `C-0342` | Come Near | `LAYER2_AI_SEARCH` | **6** |
| `C-0427` | LendKoi | `LAYER2_AI_SEARCH` | **5** |
| `C-0514` | Topsail | `LAYER2_AI_SEARCH` | **5** |
| `C-0532` | Pydantic | `LAYER2_AI_SEARCH` | **5** |
| `C-0013` | Alchemi | `LAYER1_ATS` | **4** |
| `C-0072` | Develop Health | `LAYER1_ATS` | **4** |
| `C-0086` | Elorian AI | `LAYER1_ATS` | **4** |
| `C-0105` | Glasslake | `LAYER1_ATS` | **4** |
| `C-0145` | LightFeather | `LAYER1_ATS` | **4** |
| `C-0182` | Obviant | `LAYER1_ATS` | **4** |
| `C-0211` | Prudentia Sciences | `LAYER1_ATS` | **4** |
| `C-0360` | Delos Data | `LAYER1_ATS` | **4** |
| `C-0534` | Patronus AI | `LAYER1_ATS` | **4** |
| `C-0543` | Fundamental | `LAYER2_UNLOCKED_ATS` | **4** |
| `C-0048` | cFocus | `LAYER2_AI_SEARCH` | **4** |
| `C-0091` | Erias Ventures | `LAYER2_AI_SEARCH` | **4** |

## 5. Top 15 nguồn/domain xuất hiện trong tập dữ liệu sạch

| Host | Số job |
|---|---:|
| `jobs.ashbyhq.com` | 102 |
| `talents.vaia.com` | 21 |
| `linkedin.com` | 18 |
| `job-boards.greenhouse.io` | 13 |
| `ontrac-solutions-llc.breezy.hr` | 10 |
| `jobright.ai` | 10 |
| `remoterocketship.com` | 10 |
| `ziprecruiter.com` | 9 |
| `dice.com` | 7 |
| `wellfound.com` | 7 |
| `ats.rippling.com` | 7 |
| `bebee.com` | 6 |
| `jobleads.com` | 6 |
| `recruiting.paylocity.com` | 5 |
| `remotive.com` | 5 |

---

## 6. Ghi chú vận hành (Operational Notes)

1. **Tavily Free-Tier Quota (`HTTP 432`):** Khi quét hàng loạt 431 công ty ở Layer 2, key Tavily chạm hạn mức free ở khoảng công ty thứ ~360/431. Cơ chế multi-search đã tự động dùng **Serper** để hoàn tất ~70 công ty còn lại mà không gián đoạn. Nên nạp quota hoặc đổi key Tavily trước đợt crawl diện rộng kế tiếp.
2. **Bảo vệ dữ liệu Prod (Idempotency):** Cả `07_insert_new_crawled_jobs_DRY_RUN.sql` và `08_insert_new_crawled_jobs_APPLY.sql` đều chạy trong transaction duy nhất, tự map `sales_lead.id` theo `domain → company_name → company_name_normalized`, tự bỏ qua nếu `external_job_id`, `jd_url`, hoặc `(lead_id, LOWER(TRIM(title)))` đã tồn tại trên `public_job` (`deleted = 0`), và tương thích hoàn toàn với MySQL 8.4.
3. **Thứ tự chạy khuyến nghị trên Prod:**
   - Bước 1: Chạy `02_backfill_jd_raw_text_DRY_RUN.sql` → kiểm tra output → chạy `03_backfill_jd_raw_text_APPLY.sql` (cập nhật 389 FULL JD cho 570 job cũ).
   - Bước 2: Chạy `07_insert_new_crawled_jobs_DRY_RUN.sql` → kiểm tra số `companies_matched_in_prod` và `new_jobs_inserted` → chạy `08_insert_new_crawled_jobs_APPLY.sql` (thêm 384 job mới active ≤ 60 ngày).
