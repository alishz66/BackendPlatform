# گزارش ریویو مستقل تحلیل V4، ممیزی کامل آرشیو ZIP و تحلیل تخصصی V5.md

این سند نتیجه ممیزی مستقیم و ماشینی تمام فایل‌های درون آرشیو `docs/Backend_Core_Platform_V4_FA.zip`، بازبینی انتقادی فصول ۱۶ و ۱۷ در `docs/Backend_Core_Proposal_V4_FA.md` و تحلیل تطبیقی سند پیشنهادی Codex (`docs/Backend_Core_V5_Codex.md`) است.

---

## ۱. تأیید بررسی کامل تمام ۱۲ فایل داخل `docs/Backend_Core_Platform_V4_FA.zip`

تمامی ۱۲ فایل موجود در آرشیو مستقیماً بازگشایی، مطالعه و با فایل‌های ریشه `docs/` تطبیق هش (SHA-256) داده شدند:

| ردیف | فایل داخل ZIP | حجم (بایت) | نتیجه بررسی و انطباق |
|---|---|---|---|
| ۱ | `README_FA.md` | 3,418 | مطالعه کامل؛ قاعده تقدم اسناد و مرزبندی حذف `appendix/` تأیید شد. |
| ۲ | `CODEX.md` | 1,730 | مطالعه کامل؛ تطابق دقیق SHA-256 با `docs/Backend_Core_Codex.md`. |
| ۳ | `Foundation.md` | 208,306 | مطالعه کامل (۱٬۰۱۱ خط)؛ تطابق کامل محتوا با `docs/Backend_Core_Proposal_V4_FA.md` (به‌جز ۳ خط هدر Mirror). |
| ۴ | `Implementation.md` | 8,335 | مطالعه کامل؛ ساختار سورس، قرارداد پرداخت عمومی، جداول یکپارچگی و تست‌های پذیرش بررسی شد. |
| ۵ | `Operations.md` | 20,549 | مطالعه کامل؛ تک‌مالکیت CORS، WebSocket (`seq`/`replay`)، SLOها، PITR (`pgBackRest`) و Alerting بررسی شد. |
| ۶ | `AI_Bridge.md` | 9,868 | مطالعه کامل؛ ۳ مسیر فراخوانی، Bridge/mTLS، MCP، AI Gateway، RAG (`500/75`، سقف `5` شاهد) و HITL بررسی شد. |
| ۷ | `Admin.md` | 2,983 | مطالعه کامل؛ نشست `admin.{domain}`، TOTP MFA، کوکی `__Host-admin-rt` و ماتریس ۵ نقش بررسی شد. |
| ۸ | `Clients.md` | 8,416 | مطالعه کامل؛ کلاینت‌های Angular/PWA و Flutter، کاتالوگ خطا، `If-Match` و `Idempotency-Key` بررسی شد. |
| ۹ | `contracts/Routes.md` | 5,880 | مطالعه کامل؛ تمام ۸۵ عملیات HTTP با `OpenAPI.json` تطبیق داده شدند. |
| ۱۰ | `contracts/MCP.json` | 2,714 | مطالعه کامل؛ هر ۱۰ ابزار خواندنی با `OpenAPI.json` تطبیق ماشینی شدند. |
| ۱۱ | `contracts/OpenAPI.json` | 140,062 | تطابق دقیق SHA-256 با `docs/Backend_Core_OpenAPI.json`؛ ممیزی ماشینی ۸۲ مسیر، ۸۵ عملیات، ۴۳ اسکیما و ۵ طرح امنیتی انجام شد. |
| ۱۲ | `appendix/Ideas_FA.md` | 3,496 | مطالعه کامل؛ ۶ ایده فرضی (صرفاً الهام مفهومی و خارج از دامنه پیاده‌سازی). |

---

## ۲. ریویوی انتقادی تحلیل قبلی (فصول ۱۶ و ۱۷ در `docs/Backend_Core_Proposal_V4_FA.md`)

### الف) نقاط قوت تأییدشده
- **دقت آماری و قراردادی ۱۰۰٪:** OpenAPI `3.1.0` با `info.version: "4.0.0"`، پیشوند `/api/v1`، ۸۲ مسیر، ۸۵ عملیات، ۴۳ اسکیما (۴۲ مورد با `additionalProperties: false` و تنها استثنای `StreamTicket`)، ۵ طرح امنیتی (`access`, `refresh`, `adminRefresh`, `csrf`, `service`)، ۳۵ عملیات `admin` با `x-permission == operationId`، ۲ عملیات بی‌تگ ماژول `realtime` (`stream_ticket`, `admin_stream_ticket`) و ۱۰ ابزار فقط‌خواندنی MCP همگی در ممیزی مستقل تأیید شدند.
- **طراحی معماری File Manager (فصل ۱۷):** مدل ۶ جدولی، تفکیک `Control Plane` از `Data Plane`، قفل `Content-Length` در امضای `SigV4`، قفل ردیف `SELECT ... FOR UPDATE` بین `multipart` و `Orphan GC`، هدر `Content-Security-Policy: sandbox` روی تحویل هم‌مبدأ `inline`، حفظ سازگاری `additionalProperties: false` در V4 و گیت امنیتی `scan_state == clean` پیش از RAG به‌درستی طراحی شده‌اند.

### ب) ۶ یافته جدید کشف‌شده در ریویو (موارد جامانده از تحلیل قبلی)

| شناسه / شدت | یافته ریویو | شواهد واقعی در اسناد / OpenAPI | راهکار اصلاحی مصوب |
|---|---|---|---|
| **MAJOR (`D-13`)** | **۱. ناهم‌خوانی هم‌زمانی خوش‌بینانه (`If-Match` در برابر `body.version`)** | از کل ۸۵ عملیات `OpenAPI.json`، فقط **۱ مسیر** (`POST /admin/settings/{key}`) هدر `If-Match` دارد؛ `PUT /admin/flags/{key}` فیلد `version` را در **بدنه JSON** می‌گیرد و `PUT /admin/roles/{id}` اصلاً کنترل نسخه ندارد. در `D-01..D-12` ثبت نشده بود. | ثبت `D-13`؛ استانداردسازی `If-Match` در تمام عملیات ویرایشی V4.1+ و حفظ رفتار فعلی `flags` در V4. |
| **MAJOR** | **۲. نبود قید `minimum: 1` و `maximum` روی `size` در `POST /files/upload-url`** | در `OpenAPI.json` فیلد `size` صرفاً `{"type": "integer"}` است (حتی عدد `0` یا منفی را رد نمی‌کند). در فصل ۱۷ هم `size_bytes >= 0` نوشته شده که عدد منفی می‌تواند شرط اتمیک `used_bytes + reserved_bytes + size <= hard_limit_bytes` را دور بزند. | الزام سخت `size >= 1` و `size <= MAX_FILE_SIZE_BYTES` در لایه Validation و اصلاح اسکیما در V4.1+. |
| **MAJOR** | **۳. باگ کلاسیک PostgreSQL (`NULL != NULL`) روی قید یکتای `file_folders`** | در §۱۷.۲ قید `(owner_id, parent_id, lower(name)) WHERE deleted_at IS NULL` پیشنهاد شده است. در PostgreSQL به‌صورت پیش‌فرض `NULL != NULL` است؛ بنابراین دو پوشه همنام در ریشه (`parent_id IS NULL`) یا پوشه سیستمی (`owner_id IS NULL`) بدون خطا درج می‌شوند. | استفاده از `UNIQUE NULLS NOT DISTINCT (owner_id, parent_id, lower(name)) WHERE deleted_at IS NULL` (PostgreSQL 15+) یا ایندکس روی `COALESCE(...)`. |
| **MAJOR** | **۴. ابهام حسابداری سهمیه برای `file_versions` و `file_derivatives`** | فصل ۱۷ مشخص نکرده است `storage_quotas.used_bytes` فقط نسخه فعال (`current_version`) را می‌شمارد یا مجموع تمام نسخه‌های `file_versions` و مشتقات را. اگر نسخه‌های قبلی شمرده نشوند، آپلود مکرر نسخه‌ها سقف سهمیه را دور می‌زند. | تصریح اینکه `used_bytes` مجموع کل `file_versions` پاک‌سازی‌نشده (و طبق سیاست محصول، مشتقات حجیم) است و اعمال سقف `MAX_VERSIONS_PER_FILE`. |
| **MODERATE** | **۵. مسیرهای آرایه‌ای بدون صفحه‌بندی (Unbounded Arrays)** | در `OpenAPI.json`، مسیرهای `GET /admin/ai/proposals` و `GET /admin/connections` آرایه خام (`type: array`) بدون `cursor`/`limit` برمی‌گردانند که با رشد داده SLO خواندن (`p95 < 200ms`) را نقض می‌کند. تحلیل قبلی فقط `limit: 999` را ثبت کرده بود. | افزودن صفحه‌بندی `cursor` در V4.1+ (و اعمال فیلتر وضعیت فعال/سقف نگهداری در V4). |
| **MODERATE (`D-14`)** | **۶. دوپهلویی حذف قطعی فایل و `Intent.amount` صفرریالی** | (الف) §۱۷.۳ هم `?permanent=true` روی `DELETE /files/{id}` و هم `POST /files/{id}/purge` را تعریف کرده که دو مسیر موازی می‌سازد. (ب) در `OpenAPI.json`، مقدار `Intent.amount` دارای `minimum: 0` است، اما `Implementation.md` مبلغ «مثبت ریالی» می‌خواهد. | (الف) حفظ `DELETE /files/{id}` فقط برای Soft-Delete و انجام Purge منحصراً از `POST /files/{id}/purge` در V4.1+. (ب) اعمال `amount > 0` (و حداقل درگاه) در سرویس و ثبت `D-14`. |

---

## ۳. تحلیل تخصصی سند Codex (`docs/Backend_Core_V5_Codex.md`) در برابر معماری V4

سند `V5.md` چشم‌انداز درستی («ترکیب Supabase + Firebase + n8n + AI Gateway روی Python و PostgreSQL») ترسیم می‌کند و دسته‌بندی سه‌سطحی بخش ۹ (ضروری / مراحل بعدی / مقیاس بزرگ) ذهنیت مهندسی سالمی دارد؛ اما در تطبیق با وضعیت فعلی مخزن V4 نیازمند اصلاحات جدی است.

### الف) قابلیت‌های باارزش و واقعاً غایب در V4
- **Webhook Engine (بخش ۶):** V4 تنها callback ورودی درگاه و WebSocket/Outbox دارد؛ موتور Webhook خروجی (Subscription، امضای HMAC، Retry و Replay) با هزینه کم روی همان `outbox` قابل پیاده‌سازی است.
- **ابزارهای توسعه‌دهندگان (بخش ۷):** `SDK Generator` (Angular/Flutter/Python)، `API Contract Diff` و `CLI Doctor` هم‌افزایی بسیار بالایی با `Clients.md` و `STAGE 20–21` دارند.
- **زیرساخت و امنیت تکمیلی:** `PgBouncer` (ضروری برای استقرار چنداپلیکیشنی روی PostgreSQL مشترک)، `Circuit Breaker` عمومی‌شده، `Field-Level Encryption`، `API Key Management` و `Immutable Audit Log`.
- **حاکمیت AI (بخش ۲):** `Prompt Registry`، `AI Guardrails`، `PII Redaction` و `AI Evaluation` خلأهای واقعی `STAGE 16` را می‌پوشانند.

### ب) هم‌پوشانی با قابلیت‌هایی که V4 از قبل تعریف کرده است
قابلیت‌های `Dynamic Module Registry`، `Dependency Resolver` (DAG در `STAGE 01`)، `Human-in-the-loop (HITL)`، `Tool Registry (MCP)`، `Local AI Support`، `Request Deduplication (Idempotency-Key)`، `Graceful Degradation (503)` و `Circuit Breaker` پرداخت همگی در اسناد V4 تعریف شده‌اند و باید صرفاً **تعمیم داده شوند**، نه اینکه دوباره از صفر طراحی گردند.

### ج) ۵ تنش معماری و خطای اولویت‌بندی در `V5.md`
1. **تنش `Multi-Tenancy` با اصل جداسازی V4:** V4 بر «یک اپ = یک DB مستقل» استوار است. `Multi-Tenancy` تنها زمانی مجاز است که صراحتاً به **چندمستأجری درون‌اپلیکیشنی (چند سازمان داخل DB اختصاصی همان محصول با PostgreSQL RLS و `tenant_id` در JWT/Redis)** محدود شود و هرگز به ادغام چند محصول در یک DB مشترک نینجامد.
2. **ریسک نشت داده در `Semantic Cache` (ردیف ۱۲ ضروری‌های V5):** کش معنایی بدون کلیدگذاری سخت‌گیرانه `(app_id, tenant_id, principal_acl_hash, prompt_version, privacy_tier == 'public_only')` مستقیماً باعث **نشت پاسخ خصوصی کاربر A به کاربر B** می‌شود و ناقض `AI_Bridge.md` است. این قابلیت نباید در موج اول باشد و ابتدا باید روی داده‌های صرفاً عمومی و پس از `PII Redaction` محدود گردد.
3. **اولویت‌بندی معکوس در بخش ۹ (`🔴 ضروری برای V5`):** هیچ‌یک از موارد حیاتی بخش ۴ (امنیت پیشرفته) و `PII Redaction` در لیست ۱۵تایی `🔴` قرار نگرفته‌اند، در حالی که `Workflow Engine` و `Semantic Cache` در `🔴` هستند. پیش از ارسال داده به LLM خارجی یا اتصال ایجنت، `PII Redaction`، `Kill Switch` و `API Key Management` اولویت بالاتری دارند.
4. **ریسک «دایره انفجار» در Central Control Plane (بخش ۸):** اگر Control Plane دسترسی نوشتن مستقیم روی `Security Manager` و `Policies` تمام اپلیکیشن‌ها داشته باشد، خود به هدف حمله و نقطه شکست واحد تبدیل می‌شود. نسخه اول باید **فقط‌خواندنی (تجمیع Health/Metrics/Cost با mTLS)** باشد و توزیع سیاست صرفاً به‌صورت Pull امضاشده درون هر اپ انجام شود.
5. **غیبت کامل File Manager و خطر Second-System Effect:** `V5.md` با وجود اشاره به `Multimodal Gateway`، هیچ طراحی برای مدیریت فایل ندارد. مهم‌تر اینکه در حال حاضر **۰ خط کد از V4 پیاده‌سازی شده است**؛ شروع هم‌زمان ۱۵ زیرسیستم V5 پیش از تحویل هسته V4 ریسک شکست کل پروژه را به‌شدت بالا می‌برد.

---

## ۴. نقشه راه اصلاح‌شده و واقع‌بینانه (پیشنهاد نهایی)

| موج انتشار | دامنه دقیق | دلیل ترتیب‌بندی |
|---|---|---|
| **V4.0 + V4.1 (اکنون)** | پیاده‌سازی هسته V4 + ماژول File Manager فصل ۱۷ (با رفع ۶ یافته بخش ۲) + افزودنی‌های کم‌هزینه و پرارزش V5: `PgBouncer`، `CLI Doctor`، `API Contract Testing` و `Angular/Flutter SDK Generator` | رسیدن سریع به کد عملیاتی تست‌شده، رفع ریسک‌های سهمیه/هم‌زمانی و کاهش هزینه ساخت کلاینت‌ها |
| **V5.0 (موج اول)** | `Webhook Engine`، `Intra-App Multi-Tenancy (RLS)`، `Plugin SDK`، `API Versioning`، `PII Redaction + AI Guardrails + Prompt Registry`، `API Key Management + Kill Switch` | تکمیل نیازهای واقعی B2B، امنیت عملیاتی AI و توسعه‌پذیری بدون شکستن جداسازی محصولات |
| **V5.1 (موج دوم)** | `Lightweight Workflow Engine (PostgreSQL + Redis Streams)`، `Read-Only Control Plane`، `AI Agent Registry & Evaluation`، `Strict-ACL Semantic Cache` | ورود کنترل‌شده به اتوماسیون و عملیات هوشمند پس از پایداری واقعی V4 و V5.0 در تولید |
