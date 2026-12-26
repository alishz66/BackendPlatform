# BackendPlatform

مخزن مستندات معماری، قراردادهای ماشینی (`OpenAPI` / `MCP`)، پروپوزال تکمیل‌شده نسخه ۴٫۱ (شامل تحلیل سه‌نقشی و ماژول جامع File Manager)، پیشنهادهای نسخه ۵ و گزارش ممیزی و ریویو برای پلتفرم **Backend Core Platform**.

> **وضعیت فعلی مخزن:** خط پایه طراحی قراردادمحور (Contract-First Design Baseline) — هنوز کد اجرایی اپلیکیشن پیاده‌سازی نشده است و تمام فایل‌های این مخزن مستندات و قراردادهای طراحی بدون هیچ کلید یا داده حساس واقعی هستند.

## فهرست مستندات (`docs/`)

| فایل | شرح |
|---|---|
| [Backend_Core_Proposal_V4_FA.md](docs/Backend_Core_Proposal_V4_FA.md) | نسخه بازگشایی‌شده و خوانای پروپوزال V4.1 (`Foundation.md` از آرشیو ZIP): فصول پایه ۱ تا ۱۵، فصل ۱۶ (تحلیل جامع سه‌نقشی: معمار ارشد نرم‌افزار، مالک محصول، معمار ارشد AI Agent) و فصل ۱۷ (طراحی و تحلیل کامل File Manager). |
| [Backend_Core_Platform_V4_FA.zip](docs/Backend_Core_Platform_V4_FA.zip) | بسته مرجع ۱۲فایلی V4 (به‌روزشده با `Foundation.md` نسخه ۴٫۱) شامل `README_FA.md`، `CODEX.md`، `Foundation.md`، `Implementation.md`، `Operations.md`، `AI_Bridge.md`، `Admin.md`، `Clients.md`، `contracts/{Routes.md,OpenAPI.json,MCP.json}` و `appendix/Ideas_FA.md`. |
| [Backend_Core_Gemini.md](docs/Backend_Core_Gemini.md) | دستورالعمل جامع پیاده‌سازی پلتفرم در ۱۱ بخش (`01`–`11`) و ۲۵ مرحله (`STAGE 00`–`STAGE 24`). |
| [Backend_Core_Codex.md](docs/Backend_Core_Codex.md) | دستورالعمل اجرایی ۶مرحله‌ای Codex (هم‌هش با `CODEX.md` داخل ZIP). |
| [Backend_Core_OpenAPI.json](docs/Backend_Core_OpenAPI.json) | قرارداد ماشینی OpenAPI `3.1.0` نسخه `4.0.0` شامل ۸۲ مسیر، ۸۵ عملیات، ۴۳ اسکیما و ۵ طرح امنیتی (هم‌هش با `contracts/OpenAPI.json` داخل ZIP). |
| [Backend_Core_V5_Codex.md](docs/Backend_Core_V5_Codex.md) | تحلیل و پیشنهادهای Codex برای قابلیت‌های نسخه V5 (Multi-Tenancy، AI مدرن، Workflow Engine، امنیت، پایداری، ابزارهای توسعه و Control Plane). |
| [Backend_Core_Review_and_V5_Analysis_FA.md](docs/Backend_Core_Review_and_V5_Analysis_FA.md) | گزارش ممیزی کامل هر ۱۲ فایل درون ZIP، ریویوی انتقادی تحلیل V4.1 (۶ یافته جدید `MAJOR`/`MODERATE`)، تحلیل تخصصی `V5.md` و نقشه راه اصلاح‌شده (`V4.0/V4.1` → `V5.0` → `V5.1`). |

## نکته درباره دامنه
- پوشه `appendix/Ideas_FA.md` درون آرشیو ZIP صرفاً شامل ۶ ایده فرضی برای الهام مفهومی است و خارج از دامنه پیاده‌سازی هسته بک‌اند قرار دارد.
- جزئیات قراردادهای فقط‌خواندنی MCP در `contracts/MCP.json` درون آرشیو ZIP نگهداری می‌شوند (۱۰ ابزار منطبق بر `operationId`های معتبر در `OpenAPI.json`).
