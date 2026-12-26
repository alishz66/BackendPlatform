> **نسخه بازگشایی‌شده و خوانا (Unpacked Mirror)**: این فایل رونوشت دقیق و خوانای سند `Foundation.md` در داخل آرشیو `docs/Backend_Core_Platform_V4_FA.zip` است.
> **مرجع کانونیک**: `docs/Backend_Core_Platform_V4_FA.zip` (`Foundation.md` نسخه ۴.۱ — فصول ۱ تا ۱۵ حفظ‌شده + فصول ۱۶ و ۱۷).

# معماری و تنظیمات بک‌اند چندمحصولی Python

نسخه ۴.۱ (گسترش پیشنهاده V4 با حفظ سازگاری کامل) | مشخصات طراحی عمومی، بدون پروژه پیش‌فرض؛ شامل تحلیل جامع چندنقشی (فصل ۱۶) و مشخصات کامل ماژول مدیریت فایل (فصل ۱۷). این سند هیچ سرویس عملیاتی یا کلید واقعی ایجاد نمی‌کند. راهنمای مکمل در Operations.md است.

## ۱. تصمیم معماری

برای هر محصول یک FastAPI مستقل و قابل استقرار، یک پایگاه داده و یک مجموعه حساب و نشست جدا در نظر بگیر. کد عمومی در پکیج‌های نسخه‌دار پایتون توزیع شود. هیچ محصولی مستقیم به جدول محصول دیگر وصل نشود. هزینه اولیه با یک VPS، یک Nginx، یک PostgreSQL و یک Redis الزامی برای سهمیه و کش کنترل می‌شود. خرابی میزبان همچنان همه محصولات را متوقف می‌کند. نسخه پشتیبان باید خارج از میزبان باشد.

```mermaid
flowchart TD
    C["Angular / Flutter"] --> G["Nginx · HTTPS"]
    G --> A["FastAPI مستقل هر محصول"]
    A --> DA[("PostgreSQL اختصاصی محصول")]
    A --> R["Redis Control / Cache"]
    A -.-> P["کتابخانه‌های نسخه‌دار"]

    P --> S["SMS.ir و SMTP"]
    P --> M["زرین‌پال، زیبال و نکست‌پی"]
```

خط‌چین وابستگی کد است. پکیج‌ها پردازش شبکه‌ای مستقل ندارند. محصولات مستقل API و پنل مستقل دارند. Worker فقط برای نیاز واقعی مانند ارسال صف‌شده، پردازش فایل یا تطبیق تراکنش اضافه شود. سرویس هویت مرکزی زمانی مفید است که یک حساب مشترک یا SSO خواسته شود. یکسان بودن موبایل به‌تنهایی مجوز ادغام حساب‌ها نیست.

### ساختار مخزن و مالکیت

| مسیر پیشنهادی | مسئولیت | مرز |
|---|---|---|
| apps/{app_id} | تنظیمات، ماژول‌ها، API، migrations و تست محصول | انتشار مستقل |
| packages/core | خطا، زمان UTC، Request ID، صفحه‌بندی، سلامت، تنظیمات تایپ‌دار | بدون وابستگی به مدل محصول |
| packages/db | موتور SQLAlchemy، تراکنش، pool و الگوی Alembic | تاریخچه مهاجرت جدا |
| packages/identity | اعتبارسنجی هویت، OTP، گذرواژه، نشست، توکن و MFA | جدول و کلید داخل محصول |
| packages/access | مجوز و وابستگی‌های FastAPI | تصمیم مالکیت داخل محصول |
| packages/notifications | SMS.ir، SMTP، قالب، تحویل، سهمیه و خطا | انتخاب مخاطب با محصول |
| packages/payments | اتصال سه درگاه، تبدیل واحد، خطا و شناسه مرجع | قیمت، تخفیف و تحویل با محصول |
| packages/storage | فایل خصوصی، اعتبارسنجی، لینک موقت | مجوز دانلود با محصول |
| packages/jobs | outbox، صف، retry و کارهای دوره‌ای | صف و worker جدا برای هر محصول |
| packages/observability | گزارش ساختاریافته، متریک، ردگیری و حذف داده حساس | دسترسی محدود |
| infrastructure و docs | Compose، Nginx، TLS، پشتیبان، راهنمای رخداد و OpenAPI | بدون راز واقعی |
| templates/fastapi | الگوی محصول جدید و تست سلامت | وابستگی‌ها با نسخه قفل‌شده |

داخل ماژول محصول، router قرارداد HTTP، schema ورودی و خروجی، service قواعد کسب‌وکار، repository دسترسی به داده، policy سطح دسترسی و tasks کارهای پس‌زمینه را مدیریت می‌کنند. تغییر نسخه پکیج مشترک ابتدا روی یک محصول آزمایش شود. برای اضافه‌کردن محصول بعدی، شناسه، میزبان، DB، نقش‌ها، کلیدها، قالب‌ها، درگاه‌ها و تست جداسازی جدید تعریف شوند.

## ۲. قابلیت‌های قابل انتخاب

هویت، اعلان، فایل، پرداخت، اتصال، هوش مصنوعی و ارتباط بلادرنگ مستقل از منطق محصول فعال می‌شوند. مرجع وابستگی‌ها README_FA.md است.

## ۳. قرارداد پیکربندی

ترتیب از ضعیف به قوی، پیش‌فرض پکیج ← تنظیم مشترک محیط ← تنظیم محصول ← متغیر استقرار ← راز نصب‌شده برای همان سرویس. تعارض دو منبع برای یک راز خطای راه‌اندازی است. فایل نمونه فقط نام و مقدار ساختگی دارد. در توسعه فایل خصوصی خارج Git و Docker context، در سرور Secret Manager یا فایل فقط‌خواندنی با حداقل مجوز. برای هر راز نام مسیر با پسوند _FILE پیشنهاد می‌شود. هیچ کلیدی در Angular، Flutter، تصویر Docker، خروجی CI یا پاسخ عمومی settings قرار نگیرد.

### تنظیمات عمومی و شبکه

| متغیر | نمونه یا پیش‌فرض پیشنهادی | کاربرد |
|---|---|---|
| APP_ID / APP_NAME / ENVIRONMENT | app / نام برند / local، staging، production | شناسه از استقرار، هرگز از بدنه کاربر |
| PUBLIC_BASE_URL / API_PREFIX | https://app.example.com / /api/v1 | نشانی خارجی و پیشوند فقط یک بار |
| FRONTEND_BASE_URL / API_BASE_URL | نشانی وب / PUBLIC_BASE_URL + API_PREFIX | لینک‌های وب و کلاینت |
| INTERNAL_API_URL | http://app-api:8000 | فقط شبکه داخلی |
| ALLOWED_HOSTS / CORS_ORIGINS | app.example.com / https://app.example.com | میزبان و مبدأ دقیق با پورت |
| TRUSTED_PROXY_IPS | آدرس داخلی Nginx | اعتماد محدود به forwarded headers |
| DEBUG / DOCS_ENABLED | false / false | مستندات خصوصی در تولید |
| LOG_LEVEL / TIMEZONE / DISPLAY_TZ | INFO / UTC / Asia/Tehran | زمان ذخیره و نمایش |
| MAX_BODY_BYTES / REQUEST_TIMEOUT_SEC | 1048576 / 15 | برای آپلود مسیر جدا |
| DEFAULT_PAGE_SIZE / MAX_PAGE_SIZE | 20 / 100 | محدودیت فهرست |
| AUTH_MODE / SIGNUP_ENABLED | required یا optional یا public / true | پیش‌فرض محصول با سیاست صریح مسیرها |
| DB_HOST / DB_PORT / DB_NAME | postgres / 5432 / app_db | بدون انتشار پورت عمومی |
| DB_USER / DB_PASSWORD_FILE | app_runtime / /run/secrets/db_password | نقش اجرا بدون DDL |
| MIGRATION_DSN_FILE / DB_SSLMODE | راز مستقل / verify-full برای اتصال راه دور با CA | فقط در job مهاجرت |
| DB_POOL_SIZE / DB_MAX_OVERFLOW / DB_POOL_TIMEOUT_SEC | 3 / 2 / 5 | به ازای هر پردازش |
| REDIS_URL_FILE / REDIS_PREFIX | راز شامل ACL / prod:app: | سهمیه، کش و صف با ACL محدود |
| STORAGE_DRIVER / STORAGE_BUCKET / SIGNED_URL_TTL_SEC | local یا s3 / app-private / 300 | فایل خصوصی |
| S3_ENDPOINT / S3_REGION / S3_ACCESS_KEY_FILE / S3_SECRET_KEY_FILE | مخصوص سرویس‌دهنده | فقط در حالت s3 |
| JOBS_ENABLED / QUEUE_NAME / JOB_RETRIES | false / app.default / 3 | فقط عملیات تکرارپذیر |
| ERROR_REPORT_DSN_FILE / TRACE_SAMPLE_RATE | اختیاری / 0.05 | بدون body حساس |

بودجه اتصال برابر مجموع تعداد replica × تعداد worker × (pool_size + overflow) برای همه سرویس‌ها به‌علاوه ذخیره مدیریتی است. برای دو API با یک پردازش و اعداد جدول، سقف اتصال APIها ۱۰ است. دسترسی CONNECT عمومی روی DBهای محصول لغو شود. نقش owner، migrator و runtime جدا باشند. نقش پشتیبان فقط مجوز لازم را بگیرد. پیشوند Redis به‌تنهایی کنترل دسترسی نیست.

**کنترل راه‌اندازی** در production وجود localhost، دامنه نمونه، راز خالی یا تکراری، HTTP بیرونی، wildcard با credentials، debug، OTP ثابت، mock فعال، callback خارج از میزبان مجاز یا درگاه فعال بدون پذیرنده، راه‌اندازی را متوقف کند. قابلیت خاموش نباید راز اجباری بخواهد. میزبان سرویس خارجی فقط از فهرست مجاز خوانده شود. URL بازگشت از Host درخواست یا ورودی کاربر ساخته نشود.

## ۴. SMS.ir و کد یک‌بارمصرف

در پنل SMS.ir برای محیط تست کلید Sandbox در صورت دسترسی و برای تولید کلید عملیاتی مجزا بگیر. برای هر محصول الگوی ارسال سریع با نام برند و متغیر کد تعریف و تأیید کن. شناسه عددی و نام پارامتر را عیناً از پنل بردار. اگر پنل اجازه داد، کلیدها را به IP خروجی ثابت سرور محدود کن. موجودی، هزینه هر ارسال و رد شدن الگو پایش شوند.

| متغیر | مقدار پیشنهادی |
|---|---|
| SMS_PROVIDER / SMS_MODE | smsir / mock، sandbox یا live |
| SMS_BASE_URL / SMS_VERIFY_PATH | https://api.sms.ir/v1 و /send/verify |
| SMS_API_KEY_FILE | /run/secrets/smsir_key |
| SMS_TEMPLATE_LOGIN / SMS_TEMPLATE_RESET / SMS_TEMPLATE_CHANGE | سه شناسه عددی تأییدشده مربوط به همان اپ |
| SMS_CODE_PARAMETER | Code، منطبق با الگوی تأییدشده |
| SMS_LINE_NUMBER | فقط برای مسیرهای ارسال عادی در صورت نیاز، خارج از بدنه Verify |
| SMS_CONNECT_TIMEOUT_SEC / SMS_READ_TIMEOUT_SEC | 3 / 8 |
| OTP_DIGITS / OTP_TTL_SEC / OTP_COOLDOWN_SEC | 6 / 180 / 60 |
| OTP_MAX_ATTEMPTS / OTP_SEND_PER_TARGET_HOUR / OTP_SEND_PER_IP_HOUR | 5 / 5 / 30 |
| OTP_HMAC_KEY_FILE / OTP_DAILY_BUDGET | کلید مستقل / سقف روزانه مصوب هر محصول به تعداد پیام |

نمونه متن الگو «کد ورود به نام برند #Code# است. اعتبار ۳ دقیقه. کد را در اختیار دیگران نگذارید.» نحو جایگزینی را با الگوی پنل یکسان کن. نام پارامتر API بدون علامت‌های قالب است.

**قرارداد ارسال** POST به https://api.sms.ir/v1/send/verify با Content-Type برابر application/json و هدر x-api-key از راز سرور. مثال غیرقابل ارسال برای نمایش ساختار است.

```json
{"mobile":"9XXXXXXXXX","templateId":123456,"parameters":[{"name":"Code","value":"048213"}]}
```

ورودی ۰۹، 09، 989 و +989 پس از تبدیل ارقام فارسی و عربی و اعتبارسنجی به +989XXXXXXXXX ذخیره شود. آداپتور نمونه، مطابق مثال مرجع، ۱۰ رقم بدون +98 می‌فرستد. قالب عملی را در Sandbox آزمایش کن. کد رشته است تا صفر ابتدایی حفظ شود. HTTP موفق همراه status برابر 1 پذیرش درخواست است. data.messageId و در صورت وجود data.cost را برای پیگیری ثبت کن. پذیرش معادل تحویل نیست. Verify در SMS.ir برای ارسال الگوست. تطبیق کد کاربر با بک‌اند است.

### چرخه OTP

1. POST /auth/otp/request با target، channel و purpose مجاز. مقصد، IP و بودجه کل محصول پیش از ارسال در یک عملیات اتمیک بررسی شوند. برای شماره ناشناخته در بازیابی همان پاسخ عمومی داده شود.
2. شناسه تصادفی challenge و کد تصادفی امن تولید شود. HMAC-SHA256 با راز مستقل روی ترکیب ساختاریافته app، مقصد، هدف، شناسه و کد ذخیره شود. کد خام در لاگ، صف ماندگار، telemetry یا پاسخ قرار نگیرد. تست محلی با صندوق آزمایشی محدود انجام شود.
3. یک چالش فعال برای هر مقصد و هدف. ارسال مجدد کد قبلی را باطل کند و سهمیه ساعتی را صفر نکند. خطای قطعی ارسال چالش را ببندد. در timeout نامعلوم تکرار فوری نشود.
4. پاسخ 202 شامل challenge_id، expires_in و retry_after باشد. POST /auth/otp/verify با challenge_id و code، تحت قفل یا عملیات اتمیک، انقضا و تعداد تلاش را بررسی کند. مقایسه زمان‌ثابت و مصرف یک‌باره الزامی است. شکست باید شمارنده را حتی در صورت پاسخ خطا ثبت کند.
5. کد ورود فقط برای ورود است. بازیابی مجوز کوتاه یک‌بارمصرف تغییر رمز می‌دهد. تغییر موبایل نیازمند تأیید هویت فعلی و مقصد جدید است. ثبت‌نام خودکار فقط پس از اثبات مقصد و مجاز بودن signup.
6. خطای سهمیه 429 با Retry-After، اختلال سراسری 503 و کد اشتباه یا منقضی پیام یکسان بگیرد. در قطع کنترل سهمیه ارسال پرهزینه متوقف شود. برای عملیات مدیریتی حساس از Passkey یا TOTP با بازیابی کنترل‌شده استفاده شود.

## ۵. ایمیل، رمز عبور و کلیدها

| تنظیم | قرارداد پیشنهادی |
|---|---|
| EMAIL_MODE / SMTP_HOST | mock محلی، smtp واقعی / میزبان ارائه‌دهنده منتخب |
| SMTP_TLS / SMTP_PORT | starttls روی 587 یا implicit TLS روی 465 طبق سرویس |
| SMTP_USER / SMTP_PASSWORD_FILE | نام کاربری سرویس و رمز برنامه در /run/secrets/smtp_password |
| EMAIL_FROM / EMAIL_FROM_NAME / EMAIL_REPLY_TO | no-reply@app.example.com / نام برند / support@app.example.com |
| SMTP_TIMEOUT_SEC / EMAIL_LINK_TTL_SEC | 10 / 900 |
| EMAIL_VERIFY_PATH / RESET_PATH | /verify-email و /reset-password در وب همان محصول |
| PASSWORD_MIN / PASSWORD_MAX | 15 و 128 نویسه، بدون کوتاه کردن پنهان |
| ARGON2_MEMORY_KIB / ARGON2_TIME / ARGON2_PARALLELISM | 19456 / 2 / 1 حداقل شروع، تنظیم با آزمون بار |
| LOGIN_FAILURE_LIMIT / LOGIN_WINDOW_SEC | پنج شکست در ۹۰۰ ثانیه برای حساب به‌همراه محدودیت IP و تأخیر افزایشی |
| SERVICE_KEYS_ENABLED / SERVICE_KEY_TTL_DAYS | false / 90 به‌عنوان سیاست داخلی |

- دامنه ارسال، SPF و DKIM طبق رکورد ارائه‌دهنده تنظیم شوند. DMARC ابتدا با گزارش‌گیری و پس از بررسی هم‌ترازی سخت‌گیرانه شود. اعتبار گواهی TLS بررسی شود. ارسال بدون TLS در تولید ممنوع است. قالب‌های تأیید ایمیل، بازیابی، تغییر رمز، ورود جدید و رسید پرداخت نسخه متنی و HTML داشته باشند. داده کاربر escape شود. برگشت دائمی پیام باعث توقف ارسال تکراری شود.
- توکن لینک ۳۲ بایت تصادفی، هش‌شده، وابسته به کاربر و هدف و تک‌مصرف باشد. GET فقط صفحه را باز کند تا اسکنر ایمیل توکن را مصرف نکند. تأیید نهایی با POST انجام شود. از fragment و حذف فوری آن از تاریخچه، صفحه بدون اسکریپت ثالث و Referrer-Policy برابر no-referrer استفاده شود. لینک بازیابی کاربر ناشناخته پاسخ متفاوت ندهد.
- رمز کاربر در فایل تنظیمات جایی ندارد. Argon2id با salt یکتای تولیدی کتابخانه، بررسی رمزهای رایج یا افشاشده و ارتقای هش هنگام ورود. paste و password manager مجاز باشند. تغییر دوره‌ای اجباری بدون نشانه افشا لازم نیست. بازیابی موفق همه نشست‌ها را لغو و پیام هشدار ارسال کند. حساب مدیر رمز اولیه مشترک ندارد.
- کلید ورودی سرویس‌به‌سرویس با شناسه عمومی، ۳۲ بایت تصادفی، نمایش یک‌باره، digest، مالک، scope، تاریخ انقضا، آخرین استفاده و وضعیت ابطال تعریف شود. راز مصرفی SMS.ir، SMTP و درگاه باید برای فراخوانی قابل بازیابی و در مخزن اسرار باقی بماند. کلید عمومی فرانت جایگزین مجوز نیست.
- توزیع رازها بر اساس نیاز باشد. مثلاً worker ایمیل به کلید امضای JWT دسترسی نگیرد. در تعویض عادی ابتدا کلید جدید، آزمون، تغییر مصرف‌کننده، سپس لغو قبلی. در افشا فوراً لغو، مهار، بررسی لاگ و صدور مجدد. هیچ راز واقعی برای تکمیل سند لازم نیست.

## ۶. Access Token و Refresh Token

| متغیر | پیشنهاد |
|---|---|
| JWT_ALGORITHM / JWT_ACTIVE_KID | RS256 ثابت / app-prod-01 |
| JWT_PRIVATE_KEY_FILE / JWT_PUBLIC_KEYS_DIR | /run/secrets/jwt_private و /run/keys/verify |
| JWT_ISSUER / JWT_AUDIENCE | https://app.example.com / app-api |
| ACCESS_TTL_SEC / CLOCK_SKEW_SEC | 600 / 30 |
| REFRESH_BYTES / REFRESH_IDLE_DAYS / SESSION_MAX_DAYS | 32 / 7 / 30 |
| MAX_SESSIONS / REFRESH_DIGEST_KEY_FILE | 5 / راز مستقل مخصوص نشست |
| WEB_REFRESH_COOKIE / COOKIE_SAMESITE | __Host-rt / Lax |
| COOKIE_HTTPONLY / COOKIE_SECURE / COOKIE_PATH | true / true / مسیر ریشه، بدون Domain |
| CSRF_HEADER / CSRF_KEY_FILE | X-CSRF-Token / راز مجزا برای اتصال به نشست |

۱. ورود موفق یک session و یک خانواده refresh برای همان دستگاه می‌سازد. Access یک JWT کوتاه با sub شناسه داخلی، sid نشست، jti شناسه توکن، iss، aud، iat، nbf، exp و نوع access است. هیچ شماره تلفن، رمز یا کلید حساس داخل آن قرار نگیرد. پاسخ شامل access_token، token_type برابر Bearer و expires_in برابر 600 با Cache-Control برابر no-store است.

۲. هر API امضا، الگوریتم از پیش تعیین‌شده، kid از فهرست محلی، نوع، زمان، صادرکننده، مخاطب، وضعیت نشست و کاربر را کنترل کند. هیچ مسیر فایل یا URL از هدر توکن خوانده نشود. بررسی sid در DB برای نسخه اول امکان خروج فوری می‌دهد. در صورت کش، ابطال هم‌زمان و رفتار قطع کش تعریف شود. تغییر نقش حساس از داده جاری خوانده شود.

۳. Refresh یک رشته تصادفی opaque است. سرور فقط HMAC توکن و شناسه خانواده، زمان ایجاد، مهلت، used_at، replaced_by و revoked_at را نگه دارد. POST /auth/refresh با قفل ردیف، معتبر بودن خانواده و مهلت‌ها را بررسی کند. در همان تراکنش قبلی مصرف و جانشین ساخته شود. تاریخ انقضای جانشین کمینه هفت روز بعد و سقف ۳۰ روز از ورود نخست است.

۴. ارائه مجدد توکن مصرف‌شده، کل خانواده همان نشست را لغو می‌کند. ابتدا لغو commit شود، سپس 401 و ثبت هشدار. سوابق مصرف‌شده تا پایان عمر خانواده برای کشف تکرار باقی بمانند. توکن ناشناخته نباید نشست دلخواهی را باطل کند. در قطع شبکه پس از چرخش، تکرار کور انجام نشود. سیاست سخت‌گیرانه این نسخه ممکن است ورود دوباره کاربر واقعی را لازم کند.

۵. خروج دستگاه، sid و خانواده فعلی را می‌بندد و کوکی با همان نام و مسیر پاک می‌شود. خروج همه، تغییر رمز و مسدودسازی تمام خانواده‌ها را می‌بندند. هنگام چرخش عادی کلید امضا، کلید عمومی قدیم تا پایان اعتبار accessهای قدیمی و تلورانس زمان باقی بماند. در افشای کلید، اعتماد به آن فوراً قطع شود.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant D as Session DB
    C->>A: Login
    A->>D: Create session and digest R1
    A-->>C: A1 and R1
    C->>A: Refresh R1
    A->>D: Lock and consume R1, insert R2
    A-->>C: A2 and R2
    C->>A: Reuse R1
    A->>D: Revoke session family
    A-->>C: 401
```

### Angular و Flutter

| موضوع | Angular / PWA | Flutter بومی |
|---|---|---|
| Access | فقط حافظه، Authorization Bearer برای مبدأ مجاز | حافظه |
| Refresh | کوکی HttpOnly با تنظیمات جدول، هرگز JSON وب | پاسخ اختصاصی موبایل روی TLS و ذخیره امن Keychain یا Keystore-backed |
| راه‌اندازی دوباره | دریافت CSRF وابسته به نشست، سپس refresh | خواندن امن و refresh |
| هم‌زمانی | یک درخواست مشترک و هماهنگی تب‌ها با Web Locks | یک mutex و تعویض امن مقدار |
| پایان نشست | پاک‌سازی حافظه، کوکی توسط API و اطلاع به تب‌ها | حذف داده امن و حافظه |

- برای وب از یک origin برای UI و API هر محصول استفاده شود. درخواست‌های مبتنی بر کوکی شامل refresh و logout با Origin مجاز و CSRF معتبر کنترل شوند. GET /auth/csrf فقط برای نشست معتبر و مبدأ مجاز، بدون تغییر وضعیت و بدون کش. در توسعه دو پورت localhost لزوماً کوکی را جدا نمی‌کنند. نام کوکی مجزا و ترجیحاً HTTPS محلی با میزبان‌های مجزا لازم است.
- در استقرار cross-origin فقط مبدأهای صریح، Allow-Credentials و withCredentials برای مسیر لازم. cross-site واقعی ممکن است SameSite=None و Secure لازم داشته باشد و با محدودیت کوکی ثالث مواجه شود. مسیر native کوکی وب را نخواند و حالت تحویل توکن با یک پارامتر دلخواه قابل تغییر نباشد.
- فقط برای ACCESS_EXPIRED یک refresh و یک تکرار مجاز باشد. refresh و login خودشان وارد چرخه نشوند. 403 به معنای نبود مجوز است. برای نوشتن‌های حساس فقط با کلید idempotency تکرار شود. Service Worker داده احراز هویت، پرداخت و پاسخ خصوصی را کش نکند.

## ۸. پرداخت با سه درگاه مستقل

ثبت پذیرنده، تأیید دامنه، مجوز استرداد، محدودیت مبلغ، کارمزد و وضعیت فعال حساب باید برای هر محصول با پنل همان پذیرنده تطبیق داده شود. قراردادهای زیر طراحی اتصال‌اند و تراکنش واقعی انجام نشده است.

| متغیر | نمونه |
|---|---|
| PAYMENTS_ENABLED / PAYMENT_MODE | true / mock در توسعه، live فقط با تأیید پذیرنده |
| PAYMENT_PROVIDERS / PAYMENT_DEFAULT | zarinpal,zibal,nextpay / zarinpal |
| PAYMENT_CURRENCY / PAYMENT_RETURN_PATH | IRR / /checkout/result |
| PAYMENT_CALLBACK_BASE | https://app.example.com/api/v1/payments/callback |
| PAYMENT_CONNECT_SEC / PAYMENT_READ_SEC | 3 / 10 |
| PAYMENT_RECONCILE_SEC / IDEMPOTENCY_TTL_HOURS | 60 / 24، قید یکتایی مالی دائمی است |
| ZARINPAL_MERCHANT_ID_FILE | /run/secrets/zarinpal_merchant |
| ZARINPAL_BASE_URL / ZARINPAL_TEST_BASE_URL | https://payment.zarinpal.com و https://sandbox.zarinpal.com |
| NEXTPAY_API_KEY_FILE / NEXTPAY_BASE_URL | /run/secrets/nextpay_key و https://nextpay.org/nx/gateway |
| REFUND_MODE | manual پیش‌فرض تا احراز قابلیت و مجوز |
| PAYMENT_MIN_IRR / PAYMENT_MAX_IRR | بر اساس قرارداد هر درگاه، بدون حد فرضی مشترک |

### اتصال زرین‌پال V4

1. از پنل، Merchant ID محصول و دامنه پذیرفته‌شده را ثبت کن. محیط آزمایش و عملیاتی با هم ترکیب نشوند. Content-Type و Accept برابر application/json.
2. POST /pg/v4/payment/request.json روی میزبان انتخابی. نمونه بدنه با مقدار غیرواقعی:

```json
{"merchant_id":"<server-secret>","amount":1250000,"currency":"IRR","description":"درخواست پرداخت N1042","callback_url":"https://app.example.com/api/v1/payments/callback/zarinpal"}
```

3. در صورت data.code برابر 100 و authority معتبر، مقدار data.authority را به تلاش پرداخت متصل و پیش از redirect ذخیره کن. مقصد /pg/StartPay/{authority} روی میزبان همان محیط است. پاسخ خطا ممکن است در errors باشد. پاسخ ناقص موفق تلقی نشود.
4. GET بازگشت شامل Authority و Status است. تلاش را با provider و Authority ذخیره‌شده پیدا کن. Status=OK تنها اجازه بررسی است. NOK را به‌عنوان بازگشت ناموفق کاربر ثبت کن. رکورد قبلاً پرداخت‌شده هرگز تنزل وضعیت نگیرد.
5. POST /pg/v4/payment/verify.json با merchant_id، authority و amount برابر 1250000 از DB. کد 100 و ref_id معتبر برای همان تلاش مبنای تأیید است. کد 101 یعنی تأیید قبلی. اگر رسید محلی موجود است همان رسید را بده. در نبود سند کافی، وضعیت بررسی و تطبیق با پنل یا استعلام معتبر را انتخاب کن. به‌صرف 101 دسترسی جدید صادر نشود.
6. در نبود callback، تلاش‌های معلق را با گزارش پذیرنده و قابلیت استعلام فعال تطبیق بده. استرداد زرین‌پال در این سند با فرایند پنل، ثبت درخواست، مرجع، پیگیری و تأیید نهایی طراحی شده است. اتصال خودکار استرداد تا تأیید قرارداد و مجوز حساب فعال نشود. نشانی و نسخه API، میزبان شروع پرداخت و sandbox نیز قبل از انتشار با مستندات پنل تطبیق داده شوند.

### اتصال نکست‌پی

1. کلید api_key مختص پذیرنده را از پنل بگیر. برای توسعه از mock استفاده کن. آدرس Sandbox فرضی در نظر گرفته نشده است. ارسال POST با فیلدهای فرم و پاسخ JSON در تست قرارداد بررسی شود.
2. POST https://nextpay.org/nx/gateway/token با فیلدهای جدول. مبلغ فقط هنگام ورود به آداپتور تبدیل شود. مقدار غیرقابل تقسیم بر ۱۰ برای این مسیر رد شود و گرد نشود.

| فیلد | مقدار مثال |
|---|---|
| api_key | راز سرور |
| order_id | N1042A1، شناسه یکتای تلاش پذیرنده |
| amount | 125000 |
| currency | IRT |
| callback_uri | https://app.example.com/api/v1/payments/callback/nextpay |

3. code برابر -1 همراه trans_id معتبر یعنی توکن صادر شده است. قبل از هدایت به https://nextpay.org/nx/gateway/payment/{trans_id} توکن، واحد، مبلغ و order_id ثبت شوند.
4. GET بازگشت با trans_id، order_id و amount است. تطبیق هر سه با داده ذخیره‌شده الزامی است. مغایرت به مسیر بررسی برود. برای تأیید فقط مقادیر DB استفاده شوند.
5. POST https://nextpay.org/nx/gateway/verify با api_key، trans_id، amount برابر 125000 و currency برابر IRT. code برابر 0 و تطابق مبلغ و درخواست پرداخت برگشتی نشانه موفقیت است. طبق مستند نکست‌پی تأیید باید در مهلت ۱۰ دقیقه پس از پرداخت انجام شود. بررسی در callback فوری باشد و پایش معلق‌ها هر دقیقه اجرا شود. کد غیرصفر مجوز تحویل نیست. ابهام و خطای ارتباطی جدا از شکست قطعی ثبت شوند.
6. طبق مستند نکست‌پی تا ۲۰ دقیقه پس از تأیید، درخواست لغو از همان مسیر verify با api_key، trans_id، amount تومانی و refund_request برابر yes_money_back انجام می‌شود. پاسخ -90 بیانگر برگشت است. این عملیات از verify معمولی جدا باشد. خارج از مهلت یا در وضعیت مبهم، پرونده دستی ثبت شود. هرگز از callback عمومی استرداد آغاز نشود.

### اتصال زیبال

زیبال در اولویت دوم مسیریابی قرار می‌گیرد. ترتیب فصل‌ها بر ترتیب مسیریابی اثر ندارد.

| متغیر | قرارداد |
|---|---|
| ZIBAL_BASE_URL | https://gateway.zibal.ir |
| ZIBAL_MERCHANT_FILE | /run/secrets/zibal_merchant |
| ZIBAL_CALLBACK_URL | PUBLIC_BASE_URL + /api/v1/payments/callback/zibal |
| ZIBAL_REFUND_MODE | manual تا فعال‌سازی مستند سرویس نزد پذیرنده |

1. ثبت تلاش محلی با واحد ریال. POST /v1/request با JSON شامل merchant سرور، amount برابر 1250000 برای درخواست پرداخت این فصل، callbackUrl ثابت، orderId شناسه یکتای تلاش و description کوتاه بدون اطلاعات شخصی.
2. تنها result برابر 100 و trackId معتبر اجازه ذخیره شناسه و هدایت به /start/{trackId} می‌دهد. شناسه در پایگاه به صورت رشته دقیق ذخیره شود. مقدار merchant آزمایشی zibal در تولید رد شود.
3. بازگشت GET با trackId و success و در صورت وجود status و orderId فقط برای شروع بررسی است. تطبیق درگاه، پذیرنده، شناسه و درخواست پرداخت الزامی است. POST /v1/verify با merchant و trackId ذخیره‌شده انجام شود.
4. result برابر 100 همراه تطبیق مبلغ ریالی و شناسه‌های برگشتی به ثبت رسید منجر شود. 201 تأیید قبلی است. رسید محلی معتبر را برگردان، در نبود آن پرونده را با گزارش پذیرنده تطبیق بده. اختلاف مبلغ، پاسخ ناقص و timeout مجوز تحویل نیستند. برگشت وجه مستقل از verify و فقط با مجوز مالی انجام شود.

### اولویت و پایش سه درگاه

۱. زرین‌پال برای اتصال پیش‌فرض به‌خاطر تنوع ابزارها. ۲. زیبال برای پیگیری و امکان بازگشت وجه طبق سرویس پذیرنده. ۳. نکست‌پی برای مسیر جایگزین با قرارداد مرحله‌ای مشخص. این گزینش از فهرست پارس‌پک است و برتری سرعت یا کارمزد فعلی را اثبات نمی‌کند.

در هر محیط تنها درگاه‌های آزمایش‌شده و فعال از GET /payments/providers بازگردند. ترتیب پیشنهادی، درگاه سالم پیش‌فرض سپس جایگزین‌هاست. نرخ موفقیت فنی را با حذف لغو کاربر از مخرج، p95 صدور و تأیید، هزینه واقعی تسویه، تأخیر و اختلاف رسید به تفکیک درگاه بسنجید. پس از حداقل ۳۰ درخواست در پنج دقیقه و بیش از ۲۰٪ خطای فنی، صدور جدید آن درگاه را ۶۰ ثانیه متوقف و با یک تلاش کنترل‌شده ارزیابی کنید. verify و تطبیق معلق‌ها متوقف نشوند. تغییر درگاه به معنای انتقال تلاش قبلی نیست.

[مقایسه پارس‌پک](https://parspack.com/blog/online-business/payment-gateway) · [مرجع زیبال](https://help.zibal.ir/ipg/) · [نمونه فنی غیررسمی زیبال](https://github.com/SeniorAm/game-server-payment-gateways/blob/main/docs/fa/03-zibal.md). پیش از انتشار، رفتار sandbox، مجوز و قرارداد پاسخ‌ها با پنل فعال هر سه درگاه تطبیق داده شود.

## ۹. داده‌های هر محصول

| جدول | فیلد یا قید مهم |
|---|---|
| users / identities | UUID، وضعیت، زمان تأیید، یکتایی نوع و مقصد نرمال‌شده داخل اپ |
| credentials / roles / user_roles | هش رمز، زمان تغییر، مجوز، یکتایی عضویت |
| otp_challenges | digest، purpose، expires_at، attempts، consumed_at، مقصد محافظت‌شده |
| sessions / refresh_tokens | user_id، sid، family، digest یکتا، parent، زمان مصرف، انقضا و لغو |
| service_keys | prefix، digest، scopes، expiry و revoked_at |
| notifications | شناسه سرویس، الگو، وضعیت، زمان، هزینه، بدون کد خام |
| payment_attempts | intent_id، provider، merchant_alias، provider_token، amount_irr، sent_amount، unit، status |
| payment_events / refunds | شناسه مرجع، نوع رویداد، مبلغ، دلیل، شناسه پیگیری و زمان |
| outbox / deliveries | event_id یکتا، زمان تلاش بعدی، تحویل یکتا برای درخواست پرداخت |
| audit_log | بازیگر، رویداد، منبع، نتیجه، زمان UTC و request_id |

شناسه درگاه در ترکیب با نام درگاه و پذیرنده یکتا شود. برای استرداد مجموع مبلغ نهایی از مبلغ پرداخت بیشتر نشود. وضعیت و زمان بررسی بعدی ایندکس شوند. نسخه‌های مهاجرت به‌ازای محصول نگهداری شوند. اطلاعات مالی و سوابق لازم با حذف پروفایل به‌صورت آبشاری حذف نشوند. مدت نگهداری طبق تعهدات واقعی و سیاست حریم خصوصی تعیین شود.

## ۱۰. امنیت و عملیات

| ریسک | کنترل و آزمون |
|---|---|
| دسترسی به داده دیگری | مجوز پیش‌فرض بسته، کنترل مالکیت هر شناسه حتی فایل، جداسازی نقش مدیر، تست دو کاربر |
| تزریق و تغییر فیلد حساس | پارامترهای SQL، فهرست مجاز مرتب‌سازی و DTO جدا. role، owner، amount و paid از کاربر پذیرفته نشوند |
| XSS و CSRF | خروجی escape، CSP محدود، منع iframe غیرمجاز، nosniff، کنترل Origin و CSRF روی عملیات کوکی‌محور |
| SSRF و redirect | فهرست مجاز مقصد و scheme، منع مقصد داخلی در URL خارجی، کنترل تغییر مسیر و محدودیت timeout |
| آپلود | فایل خصوصی خارج web root، نام تصادفی، بررسی نوع واقعی و حجم، قرنطینه و اسکن، دانلود با مجوز و لینک کوتاه |
| سوءمصرف | سهمیه ترکیبی حساب، IP و محصول، محدودیت اندازه و زمان، هشدار رشد هزینه و سقف ارسال |
| زیرساخت | TLS در Nginx، تمدید و هشدار گواهی، HSTS پس از اطمینان از HTTPS، بدون انتشار DB و Redis، کانتینر غیر root |
| زنجیره تأمین | قفل وابستگی، اسکن تصویر و راز، تست مهاجرت، نسخه قابل بازگشت، دسترسی حداقلی CI |
| افشای داده | حذف Authorization، Cookie، کلید، OTP، رمز، بدنه حساس و query مربوط به callback از لاگ اپ، پراکسی و APM |
| حساب مدیر | MFA، حداقل مجوز، ثبت تغییر تنظیمات، احراز مجدد برای خروجی داده و استرداد |
| کش | کلید وابسته به محصول و کاربر، پاسخ خصوصی no-store، قطع Redis نباید مجوز دسترسی ایجاد کند |

**پایش** نرخ 5xx، p95، اشباع اتصال، صف، OTP ناموفق، هزینه SMS، برگشت ایمیل، استفاده مجدد refresh، پرداخت نامشخص، تأخیر verify و موفقیت پشتیبان‌گیری. هشدار فوری برای پرداخت تأییدشده بدون تحویل، نزدیک شدن به مهلت نکست‌پی و مغایرت مبلغ. از شماره موبایل یا شناسه نشست به‌عنوان برچسب متریک استفاده نشود.

**پشتیبان و بازیابی** برای نسخه آزمایشی، بکاپ رمزگذاری‌شده روزانه هر DB و فایل‌ها در مقصد مستقل با آزمون بازیابی ماهانه. هدف اولیه RPO تا ۲۴ ساعت و RTO چهار ساعت فقط برای داده کم‌ریسک است. پیش از دریافت پول واقعی، آرشیو پیوسته WAL، بازیابی نقطه‌ای، هدف از دست رفتن داده مصوب و تست تطبیق با پذیرنده لازم است. پس از restore ارسال صف و تحویل مالی را تا تطبیق متوقف کن، نشست‌های بازگردانده‌شده را باطل و گزارش مالی را بازسازی کن. این اهداف بدون آزمون تضمین نیستند.

**انتشار** ابتدا تست و مهاجرت سازگار، سپس استقرار یک محصول، health، تست ورود و پرداخت آزمایشی و پایش. حذف ستون قدیمی در انتشار بعد انجام شود. rollback نسخه برنامه نباید داده پرداخت را پاک کند. برای اختلال سرویس خارجی فقط همان قابلیت غیرفعال شود.

### برای تبدیل این سند به تنظیمات واقعی

- مالک محصول دامنه، نام برند، روش‌های ورود، فعال بودن ثبت‌نام، دسترسی مهمان و سیاست نگهداری را تعیین می‌کند.
- پنل SMS.ir کلید، نوع محیط، شناسه الگوهای تأییدشده، نام پارامترها و سقف هزینه را تأمین می‌کند.
- سرویس ایمیل میزبان، روش TLS، کاربر، رمز برنامه، فرستنده و رکوردهای DNS را مشخص می‌کند.
- هر پذیرنده شناسه یا کلید، دامنه، حدود مبلغ، وضعیت تست و مجوز بازگشت وجه را مشخص می‌کند.
- عملیات برای هر محیط و اپ کلید امضا، رازهای HMAC، نقش‌های DB، دسترسی Redis و مخزن پشتیبان را جدا تولید و نگهداری می‌کند. این مقادیر در سند یا چت وارد نشوند.
- ترتیب پیشنهادی توسعه، جداسازی DB و تنظیمات، هویت و نشست‌ها، SMS.ir و ایمیل، درخواست پرداخت و سه درگاه، تست اختلال و بازیابی، سپس انتشار محدود است.

## ۱۲. مراجع و حدود اعتبار

- [پکیج پایتون پنل SMS.ir](https://github.com/IPeCompany/SmsPanelV2.Python) و [نمونه فنی Sandbox از منبع ثالث](https://github.com/marsxx2/sms-ir-api/blob/main/docs/02-sandbox.md)
- [مستند رسمی نکست‌پی](https://nextpay.org/nx/docs) برای واحد، کدها و مهلت تأیید و برگشت
- [وب‌سایت زرین‌پال](https://www.zarinpal.com/) و [نمونه پیاده‌سازی عمومی برای تطبیق میزبان‌ها](https://github.com/azno-space/ir-payment-gateway) و [نمونه verify](https://gist.github.com/samalv84/d48639b2799d5f789b7798f6fec8af6d). دسترسی به قرارداد اختصاصی پنل یا تأیید زنده API زرین‌پال انجام نشده است.
- [RFC 9700 بخش 4.14](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14)، [OWASP Session Management](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)
- [OWASP MFA و OTP](https://cheatsheetseries.owasp.org/cheatsheets/Multifactor_Authentication_Cheat_Sheet.html)، [OWASP Password Storage](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)، [NIST SP 800-63-4 FAQ](https://pages.nist.gov/800-63-4-Implementation-Resources/faqs/index.html)
- [FastAPI Security](https://fastapi.tiangolo.com/reference/security/) و [PostgreSQL REVOKE](https://www.postgresql.org/docs/current/sql-revoke.html)

این سند جایگزین آزمون امنیتی سامانه پیاده‌سازی‌شده، تأیید پنل پذیرنده یا آزمون واقعی تحویل پیام نیست.

## ۱۴. Redis در زیرساخت مشترک

PostgreSQL مرجع درخواست پرداخت، نشست، پرداخت و لاگ مالی است. Redis برای سهمیه، چالش موقت، کش عمومی و توزیع کار استفاده می‌شود. داده‌ای که با حذف Redis از بین می‌رود نباید شامل تنها نسخه رویداد مالی باشد.

| تنظیم | پیشنهاد |
|---|---|
| REDIS_ENABLED / REDIS_PREFIX | true / production:app:v4: |
| REDIS_CACHE_URL_FILE / REDIS_CONTROL_URL_FILE | دو اتصال با رمز و ACL جدا، جایگزین REDIS_URL_FILE عمومی |
| REDIS_CONNECT_TIMEOUT_MS / REDIS_TIMEOUT_MS | 500 / 1000، با آزمون بار اصلاح شود |
| REDIS_POOL_MAX / REDIS_TLS | 10 برای هر پردازش و اتصال، TLS برای شبکه راه دور |
| RECONCILE_INTERVAL_SEC / OUTBOX_BATCH | 60 / 50 |

| کلید پس از prefix | مدت | کاربرد |
|---|---|---|
| otp:{challenge} | ۱۸۰ ثانیه | HMAC و تعداد تلاش، مصرف اتمیک |
| send:{targetDigest} و ip:{ipDigest} | ۳۶۰۰ ثانیه | سهمیه با افزایش و زمان انقضای اتمیک |
| cooldown:{targetDigest} | ۶۰ ثانیه | جلوگیری از ارسال دوباره |
| fill:{cacheKey} | ۵ ثانیه | کاهش درخواست هم‌زمان برای cache miss |
| jobs:core | تا تأیید پردازش و پاک‌سازی کنترل‌شده | Redis Streams با consumer group و بازیابی از outbox |

- برای کنترل و کش دو instance روی همان سرور پیشنهاد می‌شود. کنترل با noeviction و AOF و کش با allkeys-lru و بودجه حافظه مستقل. در حالت تک instance از noeviction استفاده و حجم کش محدود شود. DB index جداسازی امنیتی نیست. کاربر هر محصول فقط الگوی کلید و دستورهای لازم را داشته باشد. دستورهای مدیریتی و پورت عمومی بسته باشند.
- اگر OTP در Redis است، جدول چالش فصل ۹ تنها metadata ممیزی نگه دارد. پس از خرابی یا بازیابی snapshot قدیمی، namespace چالش‌ها عوض و کدهای قبلی نامعتبر شوند. نبود کنترل سهمیه به 503 برای ورود حساس و ارسال منجر شود. نبود کش عمومی خواندن محدود از DB را مجاز می‌کند. نشست از DB اعتبارسنجی شود.
- پردازشگر پس از commit پیام را ACK کند. پیام رهاشده دوباره تخصیص یابد. رکورد outbox تا ثبت موفقیت مصرف‌کننده باقی بماند. پیام تکراری با event_id خنثی شود. retry با فاصله و سقف فقط برای کار تکرارپذیر و پس از آن صف خطا. Redis lock جایگزین قید یکتا و قفل DB نیست.
- متریک‌های حافظه، evictions، hit ratio، تأخیر، خطای اتصال، قدیمی‌ترین پیام پردازش‌نشده و عمر رویداد پایش شوند. آزمون حذف کامل کش فقط در محیط تست انجام شود.

## ۱۵. جداسازی پنل، دامنه و نسخه

برای هر محصول یک استقرار Angular پنل، یک مبدأ مستقل، یک مسیر admin در همان بک‌اند محصول، نقش و نشست مدیریتی مخصوص آن در نظر گرفته شود. مخزن و مؤلفه‌های UI مشترک مجازند. اپ مشتری امکان تعویض app_id یا بالا بردن نقش با تغییر header ندارد. جزئیات در Admin.md آمده است.

---

## ۱۶. تحلیل جامع چندنقشی پلتفرم (نسخه ۴.۱)

این فصل حاصل بازبینی کامل و تطبیقی کلیه اسناد و قراردادهای مخزن `BackendPlatform` و بسته طراحی نسخه ۴ (`Backend_Core_Platform_V4_FA.zip`) همراه با دستورالعمل جامع پیاده‌سازی در `docs/Backend_Core_Gemini.md` (۱۱ بخش شماره‌گذاری‌شده `01` تا `11` و ۲۵ مرحله `STAGE 00` تا `STAGE 24`) است. تحلیل زیر با رعایت اصل جداسازی دغدغه‌ها و حفظ کامل فصول ۱ تا ۱۵ سند پایه، از منظر سه نقش تخصصی تدوین شده تا نقشه راه، تصمیمات معماری، مرزهای محصولی و آمادگی هوش مصنوعی پیش از ورود به کدنویسی نهایی تثبیت شوند.

### فهرست اسناد بررسی‌شده و نقش‌های تحلیل‌گر

| ردیف | منبع / فایل بررسی‌شده | مشخصات تأییدشده در مخزن | دامنه ارجاع در تحلیل |
|---|---|---|---|
| ۱ | `docs/Backend_Core_Gemini.md` | ۱٬۰۹۸ خط؛ ۱۱ بخش (`01`–`11`) و ۲۵ مرحله (`STAGE 00`–`STAGE 24`) | معمار ارشد، مالک محصول، معمار AI |
| ۲ | `docs/Backend_Core_Codex.md` | ۱۵ خط؛ ۶ فاز ترتیبی اجرا (هم‌خوان و هم‌هش با `CODEX.md`) | معمار ارشد، مالک محصول |
| ۳ | `docs/Backend_Core_OpenAPI.json` | ۵٬۹۴۸ خط؛ OpenAPI `3.1.0` نسخه `4.0.0` (هم‌هش با `contracts/OpenAPI.json`) | معمار ارشد، مالک محصول، معمار AI |
| ۴ | `docs/Backend_Core_Platform_V4_FA.zip` | آرشیو ۱۲ فایلی حاوی اسناد پایه، قراردادها و ضمیمه مفهومی | کلیه نقش‌ها |
| ۵ | `README_FA.md` و `CODEX.md` (در zip) | ۳۸ خط و ۱۵ خط؛ قاعده تقدم اسناد، نقشه ماژول‌ها و ترتیب فازها | معمار ارشد، مالک محصول |
| ۶ | `Foundation.md` (در zip) | ۳۵۱ خط؛ فصول ۱ تا ۶، ۸ تا ۱۰، ۱۲، ۱۴ و ۱۵ (بدون تغییر مخرب) | کلیه نقش‌ها |
| ۷ | `Implementation.md` (در zip) | ۶۲ خط؛ ساختار آتی، قرارداد پرداخت عمومی، یکپارچگی داده و آزمون پذیرش | معمار ارشد، مالک محصول |
| ۸ | `Operations.md` (در zip) | ۱۲۲ خط؛ CORS تک‌مالک، WebSocket، SLOهای کارایی، PITR و مانیتورینگ | معمار ارشد، مالک محصول |
| ۹ | `AI_Bridge.md` (در zip) | ۵۲ خط؛ سه مسیر فراخوانی، Bridge، MCP، AI Gateway، RAG و HITL | معمار AI، معمار ارشد |
| ۱۰ | `Admin.md` و `Clients.md` (در zip) | ۲۵ خط و ۶۴ خط؛ پنل مستقل MFA، ماتریس ۵ نقش، راهنمای Angular و Flutter | معمار ارشد، مالک محصول |
| ۱۱ | `contracts/Routes.md` و `contracts/MCP.json` | ۸۹ خط (شاخص ۸۵ عملیات) و ۱۲۹ خط (۱۰ ابزار خواندنی MCP) | معمار ارشد، معمار AI |
| ۱۲ | `appendix/Ideas_FA.md` (در zip) | ۱۲ خط؛ ۶ ایده فرضی (صرفاً الهام مفهومی و خارج از دامنه پیاده‌سازی) | مالک محصول، معمار ارشد |

| نقش تخصصی | محور تمرکز در فصل ۱۶ و ۱۷ |
|---|---|
| **معمار ارشد نرم‌افزار (بخش ۱۶.۱ و ۱۷.۴.۱)** | یکپارچه‌سازی ساختار مخزن، قرارداد ۱۳جزئی ماژول، جداسازی داده و Redis، تاب‌آوری رویداد و پرداخت، امنیت و CORS، DR/PITR، تطبیق ۲۵ مرحله و مغایرت‌ها |
| **مالک محصول (بخش ۱۶.۲ و ۱۷.۱–۱۷.۳ و ۱۷.۴.۲)** | ارزش پیشنهادی و مرز عدم‌دخالت تجاری، پرسوناها، اولویت‌بندی فازها، شکاف‌های بک‌لاگ، KPIها و مشخصات کامل ماژول مدیریت فایل |
| **معمار ارشد AI Agent و هوش مصنوعی (بخش ۱۶.۳ و ۱۷.۴.۳)** | معماری سه‌لایه AI/Bridge/MCP، امنیت Delegation، ممیزی ۱۰ ابزار MCP، حاکمیت بودجه و HITL، پایپ‌لاین RAG/pgvector، پدافند Prompt Injection و حاکمیت عامل‌ها |

---

### ۱۶.۱ تحلیل معمار ارشد نرم‌افزار (Senior Software Architect)

#### الف) خلاصه اجرایی معماری و ارزیابی وضعیت موجود (Inventory & Baseline)

ممیزی کامل مخزن `BackendPlatform` نشان می‌دهد که پروژه در وضعیت **«طراحی قراردادمحور کامل بدون کد اجرایی (Contract-First Design Baseline)»** قرار دارد؛ یعنی هیچ کد پایتون، فایل مهاجرت Alembic، `compose.yaml` یا پوشه `platform/` در مخزن وجود ندارد و تمام چهار فایل ریشه `docs/` در کنار ۱۲ فایل درون `Backend_Core_Platform_V4_FA.zip` مرجع معماری محسوب می‌شوند.

ارزیابی ماشینی قرارداد `docs/Backend_Core_OpenAPI.json` (که با `contracts/OpenAPI.json` هم‌هش است) شاخص‌های خط پایه زیر را تأیید می‌کند:

- **مشخصات قرارداد و پیشوند**: OpenAPI `3.1.0` با `info.version: "4.0.0"` و `servers: [{"url": "/api/v1"}]`.
- **تعداد مسیرها و عملیات**: **۸۲ مسیر (`paths`)** و **۸۵ عملیات HTTP (`operationId`)** که در `contracts/Routes.md` نیز فهرست شده‌اند.
- **طرح‌واره‌ها و امنیت**: **۴۳ schema** در `components.schemas` (۴۲ مورد با `additionalProperties: false` و تنها استثنای `StreamTicket`) و **۵ طرح امنیتی (`securitySchemes`)** شامل `access` (Bearer JWT)، `refresh` (کوکی `__Host-rt`)، `adminRefresh` (کوکی `__Host-admin-rt`)، `csrf` (هدر `X-CSRF-Token`) و `service` (Bearer توکن سرویس).
- **توزیع ماژولی بر اساس `x-module` (۹ ماژول)**: `core` (۴۳ عملیات)، `billing` (۱۱ عملیات)، `ai` (۱۰ عملیات)، `bridge` (۶ عملیات)، `ops` (۵ عملیات)، `storage` (۴ عملیات)، `knowledge` (۳ عملیات)، `realtime` (۲ عملیات) و `notifications` (۱ عملیات).
- **توزیع بر اساس `tags` و شکاف برچسب‌گذاری**: `core` (۲۶)، `panel` (۲۵)، `ai` (۱۰)، `bridge` (۶)، `ops` (۵)، `storage` (۴)، `billing` (۳)، `knowledge` (۳)، `notifications` (۱)؛ **۲ عملیات ماژول `realtime` (`stream_ticket` و `admin_stream_ticket`) فاقد `tags` هستند**.
- **توزیع سطوح دسترسی (`x-access`)**: `admin` (۳۵ عملیات — همگی دارای `x-permission` هم‌نام با `operationId`)، `user` (۲۰)، `public` (۱۹)، `cookie` (۴)، `service` (۴)، `read` (۲) و `admin-session` (۱ برای `get_admin_me`).
- **ابزارهای MCP (`contracts/MCP.json`)**: **۱۰ ابزار خواندنی** (`get_config`، `get_payments_providers`، `get_ai_usage`، `get_admin_ai_usage`، `get_admin_ops_health`، `get_admin_ops_metrics`، `get_intents_id_status`، `get_admin_jobs`، `get_admin_flags`، `post_knowledge_search`) که ۱۰۰٪ با `operationId`های معتبر در `OpenAPI.json` منطبق‌اند.

**جمع‌بندی ارزیابی معماری**: هسته از نظر جداسازی کلاینت/پنل، امنیت نشست، چرخه پرداخت، معماری Redis دوگانه و ایمنی MCP بسیار بالغ طراحی شده است؛ اما در **یکپارچگی ساختار پوشه‌های کد**، **کامل‌بودن قرارداد ماژول `storage` (فقط ۴ عملیات حداقلی)**، **تغییرناپذیری برچسب‌ها/محدودیت‌های صفحه‌بندی** و **هم‌ترازی چند کلید پیکربندی و RPO بین اسناد قدیمی و جدید** نیازمند تصمیمات معماری صریح پیش از پیاده‌سازی است.

#### ب) یکپارچه‌سازی ساختار مخزن و الگوی ماژولار (Layout Reconciliation & Module Contract)

در اسناد موجود سه ساختار پوشه متفاوت مطرح شده است:
1. `Foundation.md` (فصل ۱): الگوی `apps/{app_id}` + `packages/{core,db,identity,access,notifications,payments,storage,jobs,observability}` + `templates/fastapi`.
2. `Implementation.md`: الگوی تک‌پروژه‌ای `src/{core,identity,policy,cache,events,jobs,notifications,storage,billing,realtime,bridge,mcp,ai,knowledge,admin,audit}` + `cli.py` + `compose.yaml`.
3. `Backend_Core_Gemini.md` (بخش `06`): الگوی `platform/src/{core,configuration,registry,identity,authorization,security,database,cache,events,jobs,scheduler,notifications,billing,storage,realtime,administration,audit,monitoring,bridge,mcp,ai,knowledge,approvals,feature_flags}` + `migrations/` + `templates/` + `infrastructure/` + `cli.py`.

**معماری کانونیک پیشنهادی (Modular Monolith + Versioned Reusable Core)**: برای هم‌زمان برآورده‌کردن توسعه سریع یک استقرار (`STAGE 01` تا `24`) و انتشار مستقل هر محصول (`Foundation.md` §۱ و `04` در `Backend_Core_Gemini.md`)، ساختار یکپارچه زیر تصویب می‌شود:
- **`platform/packages/`**: بسته‌های کتابخانه‌ای بدون وابستگی شبکه‌ای و بدون مدل تجاری (`platform_core`، `platform_db`، `platform_identity`، `platform_access`، `platform_notifications`، `platform_payments`، `platform_storage`، `platform_jobs`، `platform_observability`) که به‌صورت نسخه‌دار و با `uv` قابل نصب هستند.
- **`platform/src/`**: هسته مونولیت ماژولار اجرایی و رجیستری ماژول‌ها (شامل زیرسیستم‌های `core`، `configuration`، `registry`، `realtime`، `administration`، `audit`، `bridge`، `mcp`، `ai`، `knowledge`، `approvals`، `feature_flags` و لایه‌های اتصال به پکیج‌ها)، همراه با `cli.py` و `migrations/` مرکزی الگو.
- **`apps/{app_id}/`**: مانیفست و لایه استقرار مستقل هر محصول شامل تنظیمات محیطی اختصاصی، انتخاب ماژول‌های فعال، کلیدها، قالب‌های اعلان و تاریخچه مهاجرت مستقل (`alembic/` اختصاصی محصول) که توسط دستور `cli.py create-app` از روی `platform/templates/` ساخته می‌شود.

**قرارداد ۱۳ جزئی هر ماژول (`Backend_Core_Gemini.md` §04)**:
هر ماژول قابل فعال‌سازی در `src/registry/` باید یک مانیفست تایپ‌دار با هر ۱۳ عنصر زیر ثبت کند:
1. `module_id`: شناسه یکتا و هم‌تراز با `x-module` در `OpenAPI.json` (`core`، `billing`، `storage`، `notifications`، `realtime`، `bridge`، `mcp`، `ai`، `knowledge`، `ops`).
2. `version`: نسخه معنایی ماژول و نسخه قرارداد رویدادها.
3. `dependencies`: فهرست دقیق `module_id`های پیش‌نیاز (به‌عنوان مثال `knowledge` نیازمند `storage` و `core`؛ `billing` نیازمند `core` و `jobs`).
4. `config_schema`: مدل Pydantic Settings اختصاصی ماژول (اعتبارسنجی صرفاً هنگام فعال‌بودن ماژول).
5. `routers`: روترهای FastAPI منتسب به ماژول و تگ‌های OpenAPI.
6. `permissions`: فهرست دقیق کدهای مجوز منطبق بر `x-permission` / `operationId` برای ماژول‌های دارای مسیر `admin`.
7. `migrations`: مسیر اسکریپت‌های Alembic و پیشوند جدول‌های اختصاصی ماژول.
8. `events_published`: فهرست نام و `schema_version` رویدادهای ارسالی به outbox.
9. `events_subscribed`: فهرست رویدادهای دریافتی و handlerهای idempotent آن.
10. `health_checks`: تابع بررسی سلامت ماژول برای تجمیع در `/health/ready` و `/admin/ops/health` (بدون تحمیل خرابی آبشاری ماژول اختیاری بر `core`).
11. `lifecycle_hooks`: قلاب‌های `on_startup` و `on_shutdown` برای مقداردهی اولیه کلاینت‌های HTTP، poolها و بستن تمیز منابع.
12. `tests`: نشانگر مجموعه تست‌های واحد، قرارداد و جداسازی مربوط به ماژول.
13. `docs`: ارجاع به بخش قرارداد در `OpenAPI.json` و مستند راهنما.

**قواعد حاکمیتی رجیستری**:
- **بررسی چرخه DAG هنگام بوت**: رجیستری پیش از راه‌اندازی ASGI گراف وابستگی‌ها را با الگوریتم مرتب‌سازی توپولوژیک بررسی کرده و هرگونه وابستگی حلقوی یا اشاره به ماژول ناشناس را با خطای `StartupError` متوقف می‌کند.
- **قاعده ماژول غیرفعال (Zero-Route / Zero-Secret / Zero-Worker)**: ماژول غیرفعال نباید هیچ مسیری در روتر FastAPI و خروجی زنده `/openapi.json` ثبت کند، نباید هیچ worker یا job زمان‌بندی‌شده‌ای را اجرا نماید و نباید وجود رازهای اختصاصی آن (مانند `ZARINPAL_MERCHANT_ID_FILE` یا `AI_API_KEY_FILE`) را در startup اجباری کند.
- **غیرفعالسازی غیرمخرب (Non-Destructive Disablement)**: تغییر وضعیت یک ماژول یا feature flag (از طریق پیکربندی یا `PUT /admin/flags/{key}` دارای نسخه و لاگ ممیزی) هرگز نباید جداول، داده‌های مالی یا فایل‌های موجود در PostgreSQL یا Storage را حذف یا truncate کند.

#### ج) معماری داده، هم‌زمانی، Redis، رویدادها و تاب‌آوری (Stages 04, 07, 08, 10, 12)

**۱. جداسازی پایگاه داده، نقش‌ها و بودجه اتصال (Stage 04)**:
- هر محصول دارای پایگاه داده مستقل در PostgreSQL است و دستور `REVOKE CONNECT ON DATABASE <app_db> FROM PUBLIC` روی تمام DBهای محصول اعمال می‌شود تا هیچ نقش محصول دیگری دسترسی خواندن یا اتصال نداشته باشد.
- **تفکیک سه نقش پایگاه داده**:
  - `owner`: مالک اشیاء (صرفاً در نگهداری زیرساختی).
  - `migrator`: صرفاً در job مهاجرت (`MIGRATION_DSN_FILE`) با مجوز DDL برای اجرای Alembic.
  - `runtime`: نقش اجرای API و Worker (`DB_USER` / `DB_PASSWORD_FILE`) بدون هیچ مجوز DDL (`CREATE`/`ALTER`/`DROP`).
- **فرمول بودجه اتصال (Pool Sizing)**:
  $$\text{Total Connections} = \sum_{\text{services}} \big(\text{replicas} \times \text{workers} \times (\text{DB\_POOL\_SIZE} + \text{DB\_MAX\_OVERFLOW})\big) + \text{admin\_reserve}$$
  با مقادیر پایه `DB_POOL_SIZE=3` و `DB_MAX_OVERFLOW=2`، برای دو پردازش API سقف ۱۰ اتصال مصرف می‌شود و حداکثر اتصال باید با `max_connections` سرور PostgreSQL و سهمیه workerها هم‌تراز بماند.
- تمام ستون‌های زمانی با `TIMESTAMPTZ` در UTC ذخیره می‌شوند؛ هم‌زمانی خوش‌بینانه با ستون `version` و هدر `If-Match` کنترل می‌شود؛ و صفحه‌بندی فهرست‌های بزرگ فقط با Keyset Cursor روی `(created_at, id)` و ایندکس‌های مرکب `(owner_id, created_at, id)` و `(status, next_check_at)` اجرا می‌شود.

**۲. الگوی Transactional Outbox، Consumer Inbox و صف رویداد (Stage 08)**:
- تغییر وضعیت کسب‌وکار (مانند ثبت رسید پرداخت یا تایید فایل) و درج رکورد در جدول `outbox` (شامل `event_id` یکتا، `aggregate`، `seq`، `payload_version`، `created_at`، `attempts` و `next_attempt_at`) دقیقاً در یک تراکنش PostgreSQL commit می‌شوند.
- پردازشگر outbox پیام‌ها را به Redis Streams (`jobs:core`) منتقل می‌کند و تا ثبت موفقیت در مصرف‌کننده (یا عبور از سقف retry و انتقال به DLQ) رکورد outbox به‌عنوان تحویل‌شده بسته نمی‌شود.
- مصرف‌کنندگان از جدول `inbox` با قید یکتای `UNIQUE(consumer_name, event_id)` استفاده می‌کنند تا تحویل «حداقل یک‌بار» در Redis Streams به اثر «دقیقاً یک‌بار» در DB تبدیل شود. کارهای دوره‌ای (تطبیق پرداخت، پاک‌سازی فایل، ره‌گیری outbox) با قفل توزیع‌شده مبتنی بر `lease_until` و تمدید دوره اجرا می‌شوند.

**۳. معماری Redis دوقلو و تخریب تدریجی ۵۰۳ (Stage 07)**:
- وفق `Foundation.md` §۱۴ و برخلاف کلید قدیمی `REDIS_URL_FILE` در §۳، دو نمونه Redis مجزا پیش‌بینی می‌شود:
  - **نمونه Cache (`REDIS_CACHE_URL_FILE`)**: با سیاست `allkeys-lru` و بودجه حافظه مستقل برای کش خواندنی و کلید قفل موقت `fill:{cacheKey}` (۵ ثانیه) جهت مهار Cache Stampede و با Jitter روی TTL.
  - **نمونه Control (`REDIS_CONTROL_URL_FILE`)**: با سیاست `noeviction` و `AOF` فعال برای `otp:{challenge}`، شمارنده‌های اتمیک Lua (`send:{targetDigest}`، `ip:{ipDigest}`، `cooldown:{targetDigest}` با TTLهای ۱۸۰/۳۶۰۰/۶۰ ثانیه)، ticketهای یک‌بارمصرف WebSocket و Redis Streams (`jobs:core`).
- جداسازی امنیتی فقط با **کاربر و رمز ACL مجزا** به ازای هر محصول (محدود به الگوی کلید `{env}:{app_id}:v4:*` و دستورات مجاز؛ ممنوعیت `FLUSHALL`/`KEYS`/`CONFIG`) انجام می‌شود؛ DB Index جداسازی امنیتی نیست.
- **رفتار تخریب تدریجی (Graceful 503 Degradation)**: در قطع Redis Cache، خواندن محدود از PostgreSQL مجاز است. در قطع Redis Control، ارسال پیام پرهزینه (OTP/SMS) و ورود حساس باید سریع با `503 SERVICE_UNAVAILABLE` متوقف شوند تا سهمیه دور زده نشود، در حالی که PostgreSQL همچنان مرجع قطعی نشست (`sid`)، پرداخت و outbox باقی می‌ماند.

**۴. ماشین وضعیت پرداخت، واحد پولی و تاب‌آوری (Stage 10)**:
- هسته صرفاً `PaymentIntent` عمومی (`POST /internal/intents` با `subject`، `reference` و `amount_irr` مثبت، قید یکتا روی `(issuer, reference)`) و `payment_attempts` را نگهداری می‌کند؛ بدون سبد خرید، سفارش یا کیف پول تجاری.
- تمام مبالغ داخلی به **ریال صحیح (`integer IRR`)** ذخیره می‌شوند. تبدیل به تومان (`IRT`) منحصراً درون آداپتور `NextPay` انجام شده و هر مبلغ غیرقابل تقسیم بر ۱۰ در ورودی رد می‌شود (ممنوعیت گردکردن).
- **ماشین وضعیت پرداخت (`Payment.status` در `OpenAPI.json`)**: `created` ← `pending` ← `verifying` ← (`paid` | `failed` | `unknown` | `cancelled`) ← `refund_pending` ← (`partially_refunded` | `refunded`). رکورد `paid` هرگز به وضعیت پایین‌تر برنمی‌گردد؛ قید `UNIQUE(provider, merchant_alias, provider_token)` و حداکثر یک تلاش تخصیص‌یافته/باز به ازای هر intent در DB اجباری است.
- **قواعد سه درگاه**: ZarinPal V4 (`code==100` تأیید جدید، `code==101` تأیید قبلی فقط با تطبیق رسید محلی)، Zibal (`result==100` و `201`، ذخیره `trackId` به‌صورت رشته دقیق)، NextPay (`code==-1` صدور، `code==0` تأیید در مهلت **۱۰ دقیقه** پس از پرداخت، `refund_request=yes_money_back` و پاسخ `-90` در مهلت **۲۰ دقیقه** پس از تأیید).
- **Circuit Breaker و استرداد**: پس از حداقل ۳۰ درخواست در ۵ دقیقه با بیش از ۲۰٪ خطای فنی (بدون احتساب لغو کاربر)، صدور جدید آن درگاه ۶۰ ثانیه متوقف و با یک تلاش کنترلی ارزیابی می‌شود، در حالی که `verify` و `reconcile` هر ۶۰ ثانیه بدون توقف ادامه می‌یابند. استرداد در نسخه اول دستی با تفکیک درخواست‌کننده و تأییدکننده (MFA) طراحی می‌شود.

**۵. معماری ارتباط بلادرنگ (Stage 12)**:
- کلاینت با `POST /realtime/tickets` (یا `/admin/realtime/tickets`) یک ticket تصادفی با عمر حداکثر ۳۰ ثانیه دریافت می‌کند که digest آن در Redis Control ذخیره و هنگام پیام نخست `auth` در اتصال WSS (طی ۵ ثانیه) به‌صورت اتمیک مصرف می‌شود؛ توکن یا ticket هرگز در Query String قرار نمی‌گیرد.
- هر رویداد دارای `seq` تک‌افزا به ازای `(topic, resource_id)` و `version` منبع است. بافر replay برای ۱۵ دقیقه نگهداری می‌شود؛ توزیع بین replicaهای API از طریق Redis Pub/Sub پس از مصرف از Redis Streams انجام می‌شود. کلاینت کند با پیام `sync_required` و قطع اتصال به بازخوانی snapshot از REST هدایت می‌شود.

#### د) معماری امنیت، شبکه، پروفایل‌های استقرار، مشاهده‌پذیری و بازیابی بحران (Stages 02, 03, 05, 06, 13, 18, 19, 22, 23, 24)

**۱. مالکیت تک‌لایه CORS و امنیت HTTP (Stage 05)**:
- وفق `Operations.md` §۱، اولویت با پراکسی هم‌مبدأ در Nginx (`/api/v1` روی میزبان مشتری و `/api/v1/admin` روی میزبان `admin.{domain}` بدون بازنویسی مخرب پیشوند) است. در استقرارهای `explicit` متقاطع، **CORS فقط یک مالک دارد** (Middleware بیرونی ASGI در FastAPI) و Nginx نباید هدر تکراری اضافه کند.
- پیش‌درخواست‌های `OPTIONS` پیش از احراز هویت بررسی می‌شوند؛ مقایسه مبدأ به‌صورت تطابق دقیق با فهرست‌های جداگانه `WEB_ORIGINS`، `ADMIN_ORIGINS`، `WS_ALLOWED_ORIGINS` و `STORAGE_CORS` انجام شده و wildcard یا بازتاب کور ممنوع است.
- تمام پاسخ‌های خطای `4xx`/`5xx` (نظیر `401`، `403`، `409`، `422`، `429`، `500`) نیز باید هدرهای CORS معتبر، `Vary: Origin` و `Cache-Control: no-store` (برای پاسخ‌های خصوصی) را حفظ کنند. هدرهای `TRUSTED_PROXY_IPS`، `ALLOWED_HOSTS`، `MAX_BODY_BYTES=1MB` (با مسیر جدا برای آپلود مستقیم)، محافظت SSRF/Redirect و پالایش کامل `Authorization`/`Cookie`/OTP/کلید از لاگ و خطا اجباری‌اند.

**۲. هویت، چرخش RS256، نشست و تفکیک پنل (Stages 06 & 13)**:
- احراز هویت در **۷ حالت متمایز `x-access`** در `OpenAPI.json` تعریف می‌شود: `public`، `user`، `cookie`، `read`، `admin-session`، `admin` و `service` (مقدار `optional` یک تنظیم `AUTH_MODE` در `Foundation.md` §۳ برای مسیرهای عمومی/کاربری است و جزو مقادیر `x-access` در OpenAPI نیست). کلیه ۳۵ عملیات `admin` دارای `x-permission` هم‌نام با `operationId` هستند و مجوز در لایه `policy`/`access` در سرور برای هر درخواست ارزیابی می‌شود.
- Access Token با الگوریتم `RS256`، شناسه کلید `kid` محلی (ممنوعیت مطلق خواندن `jku`/`x5u` از هدر JWT)، عمر ۶۰۰ ثانیه و کنترل `iss`/`aud`/`sid` در DB صادر می‌شود. در چرخش منظم کلید امضا، کلید عمومی قبلی تا پایان عمر `ACCESS_TTL_SEC + CLOCK_SKEW_SEC` در `/run/keys/verify` باقی می‌ماند.
- Refresh Token به‌صورت رشته تصادفی ۳۲ بایتی opaque با ذخیره HMAC در DB نگهداری می‌شود. فراخوانی `/auth/refresh` تحت قفل ردیف (`SELECT ... FOR UPDATE`) توکن قبلی را مصرف و جانشین را با انقضای کشویی ۷ روزه و سقف ۳۰ روزه می‌سازد. **استفاده مجدد از توکن مصرف‌شده (`REFRESH_REUSED`) ابتدا لغو کل خانواده نشست را در DB commit کرده و سپس `401` برمی‌گرداند**.
- مسیر وب از کوکی `__Host-rt` (با `HttpOnly`، `Secure`، `Path=/`، `SameSite=Lax` بدون `Domain`) + `X-CSRF-Token` استفاده می‌کند و مسیر بومی (`/auth/native/*`) توکن opaque را صرفاً روی TLS برمی‌گرداند.
- پنل مدیریت روی `admin.{domain}` با مخاطب مستقل `{app_id}-admin`، TOTP اجباری (`/admin/auth/mfa`)، کوکی `__Host-admin-rt`، مهلت بی‌کاری ۳۰ دقیقه‌ای و سقف ۸ ساعته اجرا می‌شود.

**۳. استقرار کانتینری، ویندوز ۱۱ و مشاهده‌پذیری (Stages 02, 03, 18)**:
- دو پروفایل Docker Compose تولیدی/عملیاتی تعریف می‌شود: **پروفایل سبک (Lightweight)** شامل `api`، `worker`، `postgres`، `redis-cache`، `redis-control`، `nginx` و لاگ JSON؛ و **پروفایل کامل (Full)** با افزودن `prometheus`، `grafana`، `alertmanager`، جمع‌کننده `otel-collector` و سرویس `pgbackrest`/`backup`. همچنین ساختار استقرار میان **Development Docker Compose** (توسعه محلی با bind-mount امن و بازبارگذاری کنترل‌شده) و **Test Docker Compose** (کانتینرهای یک‌بارمصرف با volumeهای موقت ایزوله در `STAGE 22`) تفکیک می‌شود و برای تمام سرویس‌ها محدودیت منابع کانتینری (`cpus` و `mem_limit`) تعریف می‌گردد.
- سازگاری کامل با Windows 11 Docker Desktop از طریق مسیرهای نسبی امن، `line endings` استاندارد LF برای اسکریپت‌ها، کانتینرهای غیر`root`، فایل‌های راز `*_FILE` و کنترل fail-fast در تولید (رد `localhost`، دامنه نمونه، راز خالی/تکراری، `DEBUG=true` یا درگاه/OTP آزمایشی).
- برچسب متریک‌های Prometheus/OTel فقط به `(app_id, env, route_template, method, status, version, provider)` محدود شده و شناسه‌های با کاردینالیتی بالا (`user_id`، شماره موبایل، `payment_id`) مطلقاً به‌عنوان label استفاده نمی‌شوند.

**۴. بازیابی بحران و حل تعارض RPO/RTO (Stage 19)**:
- بین هدف آزمایشی `Foundation.md` §۱۰ (RPO ۲۴ ساعت / RTO ۴ ساعت) و الزام `Operations.md` §۴ و `STAGE 19`، سیاست رسمی **RPO ≤ 5 دقیقه و RTO ≤ 60 دقیقه** پیش از دریافت تراکنش واقعی تصویب می‌شود. این هدف با `pgBackRest` (فیزیکی هفتگی + تفاضلی روزانه + آرشیو پیوسته WAL با `archive_timeout=60s` و قاعده ۳-۲-۱ رمزگذاری‌شده) محقق می‌گردد.
- در بازیابی تک‌محصولی، کلاستر در محیط ایزوله بالا آمده، تنها DB محصول هدف استخراج می‌شود و پیش از بازگشایی ترافیک: (۱) ارسال صف/تحویل متوقف، (۲) رسیدها با گزارش پذیرنده‌ها تطبیق، (۳) نشست‌ها، OTPها و ticketهای قدیمی با تغییر namespace Redis ابطال و (۴) smoke test خواندنی/نوشتنی در محیط ایزوله انجام می‌شود.

---

#### هـ) ماتریس کامل تطبیق دستورالعمل‌های `Backend_Core_Gemini.md`

##### ۱. تطبیق بخش‌های شماره‌گذاری‌شده (`01` تا `11`)

| بخش | عنوان بخش در `Backend_Core_Gemini.md` | تحلیل و نگاشت معماری در نسخه ۴.۱ | وضعیت پوشش در اسناد |
|---|---|---|---|
| `01` | MANDATORY SCOPE | هسته مستقل از منطق تجاری؛ حذف کامل اپ‌های نمونه، جدول‌های سفارش/سبد، UI و `appendix/Ideas_FA.md` از طرح اجرایی | کاملاً هم‌تراز |
| `02` | READ PROJECT DOCUMENTATION | ممیزی ۴ فایل ریشه و ۱۲ فایل zip؛ تأیید ۸۵ عملیات، ۴۳ schema و ۱۰ ابزار MCP؛ ثبت ۱۲ مغایرت بین‌اسنادی | بازبینی و ممیزی‌شده |
| `03` | AUTONOMOUS EXECUTION MODE | الگوی ۱۱ آرتیفکت (`GEMINI.md` تا `WALKTHROUGH.md`) و مالکیت فایل بین عامل‌ها با بازبینی متمرکز معماری/امنیت | نگاشت‌شده در ۱۶.۳ |
| `04` | ARCHITECTURE PRINCIPLES | مونولیت ماژولار + پکیج‌های مشترک + قرارداد ۱۳جزئی ماژول + جداسازی DB + غیرفعالسازی غیرمخرب | تثبیت‌شده در ۱۶.۱.ب |
| `05` | TECHNOLOGY STACK | پشته Python/FastAPI/SQLAlchemy 2 Async/Alembic/pgvector/Redis Streams/Argon2id/RS256/`uv`/Docker/pgBackRest سازگار با Win11 | تثبیت‌شده در ۱۶.۱.د |
| `06` | RECOMMENDED PROJECT STRUCTURE | یکپارچه‌سازی `platform/src/*` با `apps/` و `packages/` بدون تکرار کد و انتزاع اضافی | مصوب در ADR-01 |
| `07` | IMPLEMENTATION STAGES | پوشش کامل مراحل `STAGE 00` تا `STAGE 24` در جدول بعدی | نگاشت کامل در زیر |
| `08` | ANTIGRAVITY ARTIFACT MANAGEMENT | چرخه وضعیت `NOT_STARTED` تا `VERIFIED` منوط به تست واقعی و ثبت شواهد در `WALKTHROUGH.md` | نگاشت‌شده در ۱۶.۳ |
| `09` | STRICT TOKEN AND CONTEXT ECONOMY | خواندن تک‌بار، شاخص‌یابی از `Routes.md` پیش از `OpenAPI.json`، ثبت `RESUME.md` پس از هر مرحله | نگاشت‌شده در ۱۶.۳ |
| `10` | AUTONOMY AND SAFETY | سیاست Mock-First، عدم اجرای ارسال واقعی SMS/ایمیل/پرداخت/AI پرهزینه، ممنوعیت حذف داده | نگاشت‌شده در ۱۶.۱ و ۱۶.۳ |
| `11` | FINAL DELIVERY | در فاز فعلی (مستندسازی R4) خروجی شامل به‌روزرسانی پیشنهاده است؛ فاز کدنویسی آینده ملزم به تحویل کامل ۲۴ مرحله و خلاصه فارسی | مرزبندی شفاف |

##### ۲. تطبیق مراحل ۲۵گانه (`STAGE 00` تا `STAGE 24`)

| مرحله | دامنه مرحله | ارجاعات متناظر در اسناد V4 و تصمیم معماری |
|---|---|---|
| `STAGE 00` | Requirement Analysis | ممیزی کل مخزن، ماتریس ۱۲ مغایرت، ثبت ریسک‌ها و ۸ تصمیم کلیدی معماری (`ADR-01` تا `ADR-08`) |
| `STAGE 01` | Core Foundation | کارخانه ASGI در `core/main.py`، رجیستری با کشف چرخه DAG، flagها، خطای استاندارد `Error`، `X-Request-ID`، `/health/live` و `/health/ready` |
| `STAGE 02` | Docker & Infrastructure | تفکیک `Development` و `Test Docker Compose` (volumeهای موقت)، پروفایل‌های سبک و کامل با محدودیت منابع (`cpus`/`mem_limit`)، Nginx، Postgres، Redis دوقلو، کانتینر غیر`root` و مسیرهای ویندوز ۱۱ |
| `STAGE 03` | Configuration & Secrets | سلسله‌مراتب `Foundation.md` §۳، پشتیبانی `*_FILE`، کنترل fail-fast تولید و ممنوعیت راز برای ماژول غیرفعال |
| `STAGE 04` | Database Foundation | SQLAlchemy 2 Async، نقش‌های `owner`/`migrator`/`runtime`، `REVOKE CONNECT`، بودجه pool، UTC، `version` و `outbox` |
| `STAGE 05` | Security | CORS تک‌مالک (پوشش `4xx`/`5xx`)، CSRF، هدرهای امنیتی، `TRUSTED_PROXY_IPS`، Rate Limit، پالایش لاگ و `audit_log` |
| `STAGE 06` | Authentication | ۷ نوع `x-access` در OpenAPI (به همراه حالت `AUTH_MODE=optional`)، OTP، Argon2id، چرخش RS256 (`kid`)، چرخش refresh opaque با ابطال خانواده، تفکیک web/native و MFA مدیر |
| `STAGE 07` | Redis | تفکیک `REDIS_CACHE_URL_FILE` (`allkeys-lru`) و `REDIS_CONTROL_URL_FILE` (`noeviction`+AOF)، ACL، قفل `fill:`، تخریب ۵۰۳ |
| `STAGE 08` | Event Bus & Jobs | `outbox` + `inbox` (`UNIQUE(consumer, event_id)`)، Redis Streams، scheduler با `lease_until`، backoff+jitter و DLQ |
| `STAGE 09` | Notification System | آداپتورهای `SMS.ir` (`/send/verify` و نرمال‌سازی ارقام فارسی/عربی) و `SMTP TLS`، قالب، بودجه، وضعیت تحویل و شکاف ثبت دستگاه `push` |
| `STAGE 10` | Generic Payment | `PaymentIntent` (`POST /internal/intents`)، سه درگاه (ZarinPal/Zibal/NextPay)، `amount_irr` صحیح، Circuit Breaker، تطبیق و عودت دومرحله‌ای |
| `STAGE 11` | Storage | خط پایه ۴ عملیاتی V4 + معماری جامع فصل ۱۷ (`StorageAdapter` محلی/S3، presigned، multipart، AV قرنطینه، پوشه‌ها، نسخه‌بندی، سهمیه) |
| `STAGE 12` | Real-Time | بلیط تک‌مصرف ۳۰ثانیه‌ای، احراز ۵ثانیه‌ای WSS، `seq` تک‌افزا، replay ۱۵دقیقه‌ای، Pub/Sub fan-out و بازخوانی REST |
| `STAGE 13` | Administration Backend | ۳۵ مسیر `admin` با `x-permission` هم‌نام `operationId`، پنل مستقل `admin.{domain}` با MFA و افزودن مدیریت فایل در فصل ۱۷ |
| `STAGE 14` | API Bridge | رجیستری پیش‌فرض‌بسته، صف کنترل mTLS، grant یک‌طرفه `/admin/connections`، توکن ۵دقیقه‌ای سرویس، `arguments_json` ۱۶KiB |
| `STAGE 15` | MCP Server | `/mcp` Streamable HTTP با SDK رسمی، ۱۰ ابزار خواندنی `MCP.json`، OAuth 2.1 + PKCE، اسکوپ `read:{operationId}`، تزریق داخلی `Idempotency-Key` |
| `STAGE 16` | AI Gateway | آداپتورهای اختیاری (Gemini/OpenAI/OpenRouter/Local)، رزرو اتمیک بودجه، ایزوله‌سازی ۵۰۳، HITL با `digest`+MFA و رفع شکاف ثبت مدل/پرامپت |
| `STAGE 17` | Knowledge & RAG | pgvector در DB محصول، اتصال ایمن از File Manager (`scan_state=clean`)، ۵۰۰ توکن/۷۵ همپوشانی، جستجوی ترکیبی، ACL پیش/پس و ایندکس سایه |
| `STAGE 18` | Observability | Prometheus، Grafana، Alertmanager، OTel، لاگ JSON بدون PII، برچسب‌های کم‌تنوع و دو پروفایل سبک/کامل |
| `STAGE 19` | Backup & DR | `pgBackRest` + `archive_timeout=60s`، RPO ≤ 5m / RTO ≤ 60m، قاعده ۳-۲-۱ رمزگذاری‌شده، بازیابی ایزوله، تطبیق رسید و ابطال نشست |
| `STAGE 20` | Application Generator | `cli.py` با ۱۳ فرمان (`create-app` تا `generate-client`) و تولید اسکلت خالی بدون پروژه نمونه و بدون جدول تجاری |
| `STAGE 21` | Frontend Docs | OpenAPI 3.1، `Routes.md`، کاتالوگ خطا، ماتریس دسترسی، Postman و همگام‌سازی کامل با راهنمای Angular/Flutter در `Clients.md` |
| `STAGE 22` | Testing | کانتینرهای واقعی موقت Postgres و Redis + آداپتور Mock خارجی؛ تست مسابقه refresh/OTP، CORS، قطع Redis، پرداخت، RAG ACL و بازیابی |
| `STAGE 23` | Performance | بودجه SLO: خواندن `p95 < 200ms`، نوشتن داخلی `p95 < 400ms`، بلادرنگ `p95 < 1s`؛ آزمون بار ۱۰/۵۰/۱۰۰ VU و صفر ادعای اندازه‌گیری‌نشده |
| `STAGE 24` | Final Review | ماتریس پوشش، ممیزی انحراف از `OpenAPI.json`، کشف mock در تولید، بازبینی هم‌زمانی/امنیت و گزارش نهایی فارسی |

#### و) فهرست جامع مغایرت‌های بین‌اسنادی (۱۲ مورد)، ریسک‌های معماری و تصمیمات کلیدی (ADR)

##### ۱. ماتریس ۱۲ مغایرت تأییدشده میان اسناد مخزن

| شناسه | موضوع مغایرت | منبع اول | منبع دوم | حکم و رفع ابهام معماری |
|---|---|---|---|---|
| `D-01` | واگرایی سه‌گانه ساختار مخزن | `Foundation.md` §۱ (`apps/` + `packages/`) | `Implementation.md` (`src/`) و `Gemini.md` §۰۶ (`platform/src/`) | **یکپارچه‌سازی**: `platform/packages/*` به‌عنوان لایه کتابخانه + `platform/src/*` رانتایم + `apps/{app_id}` مانیفست محصول (`ADR-01`) |
| `D-02` | کمبود شدید قرارداد مدیریت فایل و تنش `confirm` سنکرون/ناهمگام | `OpenAPI.json` (`x-module: storage` فقط ۴ عملیات، ۲ schema حداقلی و خروجی انحصاری `200 File` در `/confirm`) | `Implementation.md` و `Gemini.md` (`STAGE 11`, `13`, `17`) | حفظ ۴ مسیر V4 با اسکن سنکرون AV در حالت سخت‌گیرانه V4 (`200 File` تنها پس از `clean`) + افزودن `202`/متادیتا/فهرست/پوشه/multipart/سهمیه/قرنطینه ادمین به‌عنوان افزونه‌های V4.1+ در فصل ۱۷ |
| `D-03` | عملیات بدون برچسب `realtime` و ناهم‌خوانی `tags` با `x-module` | `OpenAPI.json`: `stream_ticket` و `admin_stream_ticket` بدون `tags`؛ ادمین billing با `tags: ["panel"]` | `OpenAPI.json` `x-module: billing` و `realtime` | رجیستری و مجوز سرور بر `x-module` و `x-permission` استوار شود؛ برچسب `realtime` در به‌روزرسانی بعدی قرارداد اضافه گردد |
| `D-04` | ناهم‌خوانی هدر در `post_knowledge_search` و سقف `limit=999` | `MCP.json` فقط `{query, limit}` با `maximum: 999`؛ همچنین `get_admin_jobs` با `maximum: 999` | `OpenAPI.json` هدر الزامی `Idempotency-Key` و `Foundation.md` §۳ (`MAX_PAGE_SIZE=100`) | آداپتور MCP مقدار `Idempotency-Key` را داخلی تولید می‌کند؛ سرویس پایه `limit` را در لایه سرویس به سقف پیکربندی (`100`) محدود یا هم‌تراز کند |
| `D-05` | سخت‌گیری `additionalProperties: false` و استثنای `StreamTicket` | ۴۲ از ۴۳ schema در `OpenAPI.json` دارای `additionalProperties: false` | `StreamTicket` فاقد `additionalProperties: false` | افزودن فیلد به پاسخ `Upload` یا `File` در V4 باعث شکست کلاینت سخت‌گیر می‌شود؛ تمام توسعه‌های فصل ۱۷ با schema و مسیرهای جدید/مکمل (`FileMetadata` و ...) انجام شوند |
| `D-06` | شکاف مدیریت مدل‌ها، پرامپت‌ها و نوع `task` در AI | `Gemini.md` `STAGE 16` (model registry، prompt versioning، health) و `AI_Bridge.md` (۴ مقدار مجاز `task`) | `OpenAPI.json`: نبود `/admin/ai/models` و `/admin/ai/prompts` و `task: string` | اعتبارسنجی لیست مجاز `task` در لایه سرویس `ai` + پیشنهاد افزودن مسیرهای مدیریتی مدل و پرامپت در نسخه آتی قرارداد |
| `D-07` | کانال `push` اعلان بدون قرارداد ثبت دستگاه | `OpenAPI.json` (`POST /internal/notifications` با `enum: ["sms","email","push"]`) و `Implementation.md` | نبود هیچ مسیر ثبت یا مدیریت توکن دستگاه در `OpenAPI.json` | غیرفعال‌ماندن `push` تا زمان نصب آداپتور و افزودن جدول/مسیرهای `device_tokens` مطابق `Implementation.md` |
| `D-08` | فعال‌سازی اولیه MFA و Passkey ادمین | `Foundation.md` §۴ (اشاره به Passkey/TOTP) و `Admin.md` (`/admin/auth/mfa`) | نبود مسیر HTTP برای ثبت‌نام اولیه MFA یا بازیابی در `OpenAPI.json` | ثبت‌نام و بازیابی TOTP در V4 صرفاً از طریق CLI/عملیات امن سازمانی خارج از API عمومی انجام شود |
| `D-09` | تنش اهداف RPO و RTO | `Foundation.md` §۱۰ (هدف آزمایشی RPO 24h / RTO 4h) | `Operations.md` §۴ و `Gemini.md` `STAGE 19` (RPO ≤ 5m / RTO ≤ 60m) | تقدم با `Operations.md` §۴: پیاده‌سازی `pgBackRest` + WAL `archive_timeout=60s` پیش از فعال‌سازی پرداخت واقعی (`ADR-08`) |
| `D-10` | تکامل کلیدهای پیکربندی Redis و CORS | `Foundation.md` §۳ (`REDIS_URL_FILE`, `CORS_ORIGINS`) | `Foundation.md` §۱۴ (`REDIS_CACHE_URL_FILE`, `REDIS_CONTROL_URL_FILE`) و `Operations.md` (`WEB_ORIGINS`, `ADMIN_ORIGINS`, ...) | نسخه‌گذاری و منسوخ‌سازی تدریجی `REDIS_URL_FILE` و `CORS_ORIGINS` با نگاشت مشخص به کلیدهای تفکیک‌شده |
| `D-11` | جهش شماره‌گذاری فصول | `Foundation.md` (پرش از ۷، ۱۱، ۱۳) و `Clients.md` (پرش از ۳) | `README_FA.md` (توضیح حفظ شماره‌گذاری V3) | حفظ کامل شماره‌های تاریخی و پیوست‌کردن تحلیل جدید از فصل ۱۶ و ۱۷ |
| `D-12` | مرز مسیریابی سلامت ادمین و عمومی vs دیده‌بانی فلگ‌ها | `Admin.md` (محدودیت `admin.{domain}` به `/api/v1/admin` و سلامت محدود)؛ `README_FA.md` (عدم نمایش ماژول غیرفعال در OpenAPI) | `OpenAPI.json` (`/health/live`, `/health/ready`, `/admin/ops/health` و نمایش ابرقرارداد ۸۵تایی) | `OpenAPI.json` مرجع ابرقرارداد کل پلتفرم است؛ خروجی زنده `/openapi.json` و مسیریابی Nginx صرفاً ماژول‌ها و مسیرهای مجاز همان دامنه و استقرار را منتشر کند |

##### ۲. ثبت ریسک‌های معماری کلیدی و راهکار مهار

- **ریسک تک‌سرور (SPOF)**: در استقرار اقتصادی اولیه روی یک VPS، خرابی میزبان کل محصولات را متوقف می‌کند؛ مهار از طریق بکاپ برون‌میزبانی رمزگذاری‌شده ۳-۲-۱، تفکیک سرویس‌ها در کانتینرها و آمادگی جداسازی DB/API در فاز رشد.
- **ریسک نشت بین‌محصولی یا بین‌کاربری**: نبود جداسازی فیزیکی/منطقی کامل؛ مهار با DB مجزا + `REVOKE CONNECT`، نقش `runtime` بدون DDL، ACL مستقل Redis، مخاطب متمایز JWT (`aud`) و آزمون جداسازی دو fixture در `STAGE 22`.
- **ریسک ناسازگاری مالی یا پرداخت تکراری**: برگشت نامعلوم درگاه یا race condition در callback؛ مهار با قید یکتایی درگاه، قفل ردیف، مهلت ۱۰دقیقه‌ای NextPay، worker تطبیق ۶۰ثانیه‌ای و جلوگیری مطلق از تنزل وضعیت `paid`.
- **ریسک هدررفت منابع فایل در آپلود نیمه‌تمام**: رزرو سهمیه برای آپلودی که هرگز به `/confirm` نمی‌رسد؛ مهار با TTL کوتاه URL آپلود + garbage collector دوره‌ای برای پاک‌سازی شیء یتیم و آزادسازی سهمیه رزروشده.

##### ۳. تصمیمات کلیدی معماری (ADR-01 تا ADR-08)

| شناسه | تصمیم معماری (ADR) | دلیل فنی و اثر بر پلتفرم |
|---|---|---|
| `ADR-01` | ساختار ترکیبی `platform/packages/*` + `platform/src/*` + `apps/{app_id}` | رفع واگرایی سه‌گانه مخزن؛ هم‌زمانی اجرای مونولیت ماژولار و استخراج آینده میکروسرویس‌ها |
| `ADR-02` | تفکیک اجباری Redis به `cache` (`allkeys-lru`) و `control` (`noeviction`+AOF) با ACL مجزا | جلوگیری از حذف OTP، rate limit و ticketهای بلادرنگ بر اثر پرشدن کش عمومی |
| `ADR-03` | مالکیت تک‌لایه CORS در Middleware بیرونی ASGI (یا انتقال کامل به Edge) | حذف تداخل دوگانه هدر `Access-Control-Allow-Origin` و پوشش قطعی پاسخ‌های `4xx`/`5xx` |
| `ADR-04` | ذخیره داخلی تمام مبالغ با `integer IRR` و تبدیل منزوی در آداپتور `NextPay` | حذف خطای اعشاری و گردکردن مالی در هر سه درگاه (`ZarinPal`، `Zibal`، `NextPay`) |
| `ADR-05` | Transactional Outbox + Consumer Inbox + Redis Streams + Pub/Sub Fan-Out | تضمین یکپارچگی رویداد با DB، اثر دقیقاً یک‌بار و انتشار بلادرنگ بین replicaهای متعدد |
| `ADR-06` | `StorageAdapter` دوگانه (`LocalFilesystemAdapter` / `S3CompatibleAdapter`) + Presigned Data Plane | جلوگیری از عبور بایت‌های حجیم فایل از API، قرنطینه اجباری AV و حفظ سازگاری `additionalProperties: false` در V4 |
| `ADR-07` | محدودسازی سخت‌گیرانه `/mcp` به ۱۰ ابزار خواندنی و ممنوعیت تزریق `Idempotency-Key` از کلاینت AI | حاکمیت امنیتی Streamable HTTP با OAuth/PKCE و پیشگیری از هرگونه تغییر وضعیت یا اجرای SQL/Shell |
| `ADR-08` | تصویب `pgBackRest` + WAL `archive_timeout=60s` برای RPO ≤ 5m / RTO ≤ 60m پیش از پرداخت واقعی | حل تناقض RPO 24h vs 5m و تضمین بازیابی تک‌محصولی همراه با تطبیق رسید پذیرندگان |

---

### ۱۶.۲ تحلیل مالک محصول (Product Owner)

از منظر مالک محصول، ارزش راهبردی **Backend Core Platform V4** در تبدیل زیرساخت‌های تکراری و پرریسک نرم‌افزاری (احراز هویت، کنترل دسترسی، اعلان، پرداخت، مدیریت فایل، رویداد بلادرنگ، پنل مدیریت و دروازه هوش مصنوعی) به یک هسته قابل‌اتکا، ماژولار و مستقل از دامنه کسب‌وکار است. این تحلیل با تکیه بر `README_FA.md`، `Foundation.md`، `Implementation.md`، `Admin.md`، `Clients.md`، `Operations.md`، `AI_Bridge.md`، `CODEX.md`، `contracts/OpenAPI.json`، `contracts/Routes.md`، `contracts/MCP.json`، `appendix/Ideas_FA.md` و دستورالعمل `docs/Backend_Core_Gemini.md` تدوین شده است.

#### الف) ارزش پیشنهادی هسته و مرز اکید دامنه (Scope Governance)

طبق بخش `01. MANDATORY SCOPE` در `Backend_Core_Gemini.md` و تأکید صریح `README_FA.md` و `CODEX.md`، هسته پلتفرم صرفاً یک بنیاد بک‌اند تجاری‌ناآگاه (Business-Agnostic) است که بدون نیاز به هرگونه ماژول تجاری بالا می‌آید و مسیر `GET /api/v1/health/live`، `GET /api/v1/health/ready` و `GET /api/v1/config` را پاسخ می‌دهد. ارزش اقتصادی این تصمیم برای سازمان سه محور دارد:

1. **کاهش زمان عرضه به بازار (Time-to-Market) برای محصولات بعدی**: تیم‌های محصول به جای بازنویسی پرخطای OTP، چرخش Refresh Token، جداسازی نشست ادمین، یکپارچه‌سازی زرین‌پال/زیبال/نکست‌پی و زیرساخت بکاپ PITR، محصول جدید را با فرمان `cli.py create-app` در قالب یک اسکلت خالی و آماده تولید راه‌اندازی می‌کنند.
2. **جداسازی کامل ریسک و مالکیت داده میان محصولات**: مطابق فصل ۱ و ۱۵ `Foundation.md`، هر محصول دارای پایگاه‌داده PostgreSQL، کلید امضای JWT، فضای نام Redis و استقرار مستقل است؛ در نتیجه خطا یا تغییر در یک محصول به محصول دیگر سرایت نمی‌کند و استخراج میکروسرویس در آینده بدون درهم‌تنیدگی جداول ممکن است.
3. **اقتصاد استقرار تدریجی (Progressive Cost Control)**: پروفایل سبک استقرار (`README_FA.md` و `STAGE 02`) اجازه می‌دهد یک محصول جدید با یک مخزن، یک کانتینر API، یک Worker، Nginx، PostgreSQL و Redis با حداقل هزینه سرور شروع شود و ماژول‌های پرهزینه مانند `AI Gateway`، `Knowledge/RAG` و `Observability` کامل تنها در صورت نیاز فعال شوند.

**مرز اکید عدم شمول (Explicit Out-of-Scope)**: موارد زیر مطلقاً خارج از دامنه هسته هستند و نباید در جداول، مهاجرت‌ها، APIها یا آزمون‌های پذیرش هسته وارد شوند:
- سبد خرید، کاتالوگ کالا، موجودی انبار، اشتراک دوره‌ای، ارز/سکه بازی، سفارش یا منطق تحویل کالا (فرایند مالی هسته روی موجودیت عمومی `payment_intents` متوقف می‌شود).
- هرگونه رابط کاربری Angular، Flutter یا UI پنل مدیریت (طبق `Admin.md` و `Clients.md` فقط قرارداد API و راهنمای اتصال تحویل می‌شود).
- اپ‌های نمونه یا دموهای دائمی و **هر شش ایده فرضی در `appendix/Ideas_FA.md`**. جدول زیر نشان می‌دهد چگونه هسته این شش ایده را در آینده توانمند می‌سازد بی‌آنکه جدول یا منطق اختصاصی آن‌ها را در بر گیرد:

| ایده فرضی در `appendix/Ideas_FA.md` | قابلیت‌های هسته که بدون آلودگی دامنه به کار می‌روند | منطق اختصاصی که اکیداً در افزونه محصول آینده می‌ماند |
|---|---|---|
| **خانه‌چین** (فروشگاه نظم‌دهنده) | `File Manager` (عکس کمد)، `Payment Intents` (سه درگاه)، `OTP/Identity`، `Notifications`، `AI Gateway` اختیاری | مدل محصول، تنوع، سبد خرید، انبار، تخفیف، بسته‌بندی و مرجوعی |
| **سایه‌معامله** (شبیه‌ساز تحلیل) | `Identity`، `Realtime WS`، `AI Gateway` با بودجه و `HITL Proposals`، `Audit` | سبد سرمایه‌گذاری آزمایشی، دفتر تصمیم، بازپخش بازار (بدون معامله واقعی) |
| **رادیو نیمه‌شب** (داستان صوتی) | `Auth`، `Payment Intents` (بدون منطق اشتراک در هسته)، `Storage` (لینک موقت امن)، `AI` | مدل اشتراک هفتگی، حق دسترسی اپیزودها، جدول انتشار و پایان‌های جمعی |
| **کافه لهجه** (آموزش زبان) | `Identity/RBAC`، `Notifications`، `Payment Intents`، `AI Gateway` (نقش مصاحبه‌کننده) | پروفایل مدرس، تقویم آزاد، رزرو کلاس و جلوگیری از تداخل زمانی |
| **آزمایشگاه فرضیه** (تحلیل اسناد) | `File Manager`، `Knowledge/RAG` (pgvector و ارجاع صفحه)، `AI Usage & Budget` | گردش‌کار اختصاصی مقایسه فرضیه و گزارش‌سازی محصول |
| **باغبان مدار** (بازی ذخیره‌پذیر) | `Native Auth` (Flutter)، `Payment Intents` (تأیید یک‌بارمصرف رسید)، `AI` راهنما | وضعیت جهان بازی، چیدمان، مأموریت‌ها، حل تعارض ذخیره و دفتر کل سکه |

#### ب) پرسوناهای مصرف‌کننده و نقشه سفر (Personas & Journeys)

موفقیت یک پلتفرم هسته تنها با پایداری کد سنجیده نمی‌شود، بلکه به اصطکاک پایین برای چهار پرسونای مصرف‌کننده آن وابسته است (`Admin.md`، `Clients.md` و مراحل `STAGE 13`، `STAGE 20` و `STAGE 21`):

1. **توسعه‌دهنده بک‌اند محصول (Product Backend Developer)**
   - **هدف**: راه‌اندازی سریع یک محصول جدید بدون ساخت مجدد زیرساخت امنیت و پرداخت.
   - **نقشه سفر**: اجرای `cli.py create-app` برای ساخت اسکلت خالی ← انتخاب ماژول‌های مورد نیاز (`enable-module` / `disable-module`) ← اجرای `validate-config` و `generate-secrets` ← اجرای `migrate` روی DB اختصاصی محصول ← افزودن ماژول دامنه کسب‌وکار در کنار هسته و اتصال به پرداخت از طریق فراخوانی سرویس‌توکن `POST /internal/intents` و دریافت رویداد از `outbox` ← بررسی پوشش قرارداد با `generate-openapi`.
   - **نیاز کلیدی**: خطای سریع در راه‌اندازی برای تنظیمات ناامن (`STAGE 03`)، عدم اجبار به کلیدهای ماژول‌های غیرفعال، و یکپارچگی ساختار پوشه‌ها (`packages/` در برابر `platform/src/`).

2. **توسعه‌دهنده فرانت‌اند و موبایل (Angular/PWA & Flutter Developer)**
   - **هدف**: پیاده‌سازی امن و بدون خطای احراز هویت، آپلود فایل، پرداخت و ارتباط زنده با اتکا به قرارداد رسمی.
   - **نقشه سفر (`Clients.md` و `STAGE 21`)**:
     - دریافت `OpenAPI 3.1` (`contracts/OpenAPI.json`)، نمایه سبک `contracts/Routes.md`، کاتالوگ خطا (`code` پایدار + `request_id`) و ماتریس دسترسی (`x-access` و `x-permission`).
     - در **Angular/PWA**: مدیریت وضعیت با `Signals` (`initializing | guest | authenticated | expired`)، دریافت `GET /auth/csrf` سپس `POST /auth/refresh` با کوکی `__Host-rt`، همگام‌سازی تب‌ها با `Web Locks` و `BroadcastChannel` (بدون اشتراک توکن)، و یک بار `replay` ایمن روی `ACCESS_EXPIRED`.
     - در **Flutter بومی**: استفاده از مسیرهای `/auth/native/*` با `refresh_token` در بدنه روی TLS و ذخیره در `Keychain`/`Keystore` (ممنوعیت `SharedPreferences`)، یک `mutex` متمرکز برای چرخش توکن، باز کردن درگاه پرداخت در مرورگر سیستم و بازگشت از طریق `App Links`/`Universal Links` با تکیه بر `GET /intents/{id}/status`.
     - در **آپلود و وب‌سوکت**: دریافت URL امضاشده از `POST /files/upload-url` و ارسال `PUT` مستقیم بدون ارسال هدر `Authorization` اپ یا کوکی؛ دریافت بلیط تک‌مصرف از `POST /realtime/tickets` و اتصال به `/api/v1/realtime/ws` همراه کنترل `seq` و بازخوانی REST در `sync_required`.

3. **اپراتور و مدیر محصول (Product Operator / Admin — پنج نقش `Admin.md`)**
   - **هدف**: نظارت عملیاتی، پشتیبانی کاربران، مدیریت مالی، ممیزی و تأیید تصمیم‌های حساس بدون دسترسی مستقیم به DB یا رمزها.
   - **نقشه سفر (`Admin.md` و `STAGE 13`)**: ورود روی دامنه مجزای `admin.{domain}` از طریق `POST /admin/auth/login` و تکمیل اجباری TOTP MFA در `POST /admin/auth/mfa` برای دریافت توکن ۵ دقیقه‌ای با audience `{app_id}-admin` و کوکی `__Host-admin-rt` (مهلت بیکاری ۳۰ دقیقه / سقف ۸ ساعت) ← فراخوانی `GET /admin/me` برای ساخت پویای منو و دکمه‌ها بر اساس `permissions` دقیق `Routes.md`.
   - **تفکیک پنج نقش مصوب**:
     - **مدیر محصول (Product Manager)**: مدیریت تنظیمات عمومی (`POST /admin/settings/{key}`)، پرچم‌ها (`PUT /admin/flags/{key}`) و نقش‌ها (`POST /admin/roles` و `PUT /admin/roles/{id}`)، بدون مجوز تأیید مالی خودکار.
     - **پشتیبان (Support)**: مشاهده اطلاعات ماسک‌شده کاربران (`GET /admin/users/{id}`)، لغو نشست (`POST /admin/users/{id}/revoke`) و مشاهده وضعیت پرداخت، بدون تغییر مالی.
     - **مالی (Finance)**: مشاهده `GET /admin/payments`، تطبیق دستی `POST /admin/payments/{id}/reconcile` و ثبت درخواست عودت `POST /admin/payments/{id}/refunds`.
     - **تأییدکننده (Approver)**: تصمیم‌گیری با MFA روی درخواست عودت فرد دیگر (`POST /admin/refunds/{id}/decision`) یا پیشنهاد هوش مصنوعی (`POST /admin/ai/proposals/{id}/decision`) — تضمین تفکیک وظایف (Segregation of Duties).
     - **ممیز (Auditor)**: خواندن فقط‌خواندنی `GET /admin/audit` بدون امکان تغییر داده یا مشاهده رازها و کدهای OTP.

4. **مصرف‌کننده هوش مصنوعی و یکپارچه‌سازی (AI Agent & MCP Consumer)**
   - **هدف**: بهره‌گیری کنترل‌شده از قابلیت‌های خواندنی پلتفرم، جستجوی دانش و اجرای امن بین‌محصولی بدون عبور از مرز مجوز.
   - **نقشه سفر (`AI_Bridge.md`، `STAGE 14–17`)**: اتصال سرویس خارجی از طریق OAuth 2.1 + PKCE به `/mcp` (`initialize` → `tools/list` → `tools/call` برای ۱۰ ابزار خواندنی `contracts/MCP.json`)؛ یا فراخوانی بین‌محصولی با گرنت تاییدشده `POST /admin/connections/{id}/accept` و `/bridge/invoke`؛ یا ثبت اجرای دستیار از طریق `POST /ai/runs` با کنترل بودجه توکن، رزرو اتمیک و ارجاع تاییدشده به اسناد `Knowledge/RAG`.

#### ج) نقشه راه اولویت‌بندی‌شده انتشار و نگاشت به فازهای `CODEX.md` و مراحل `Backend_Core_Gemini.md` (`STAGE 00`–`STAGE 24`)

برای جلوگیری از توسعه پراکنده و کاهش ریسک یکپارچه‌سازی، انتشار پلتفرم در **سه موج (Release Wave)** اولویت‌بندی می‌شود که دقیقاً با ترتیب ۶مرحله‌ای `CODEX.md` و ۲۵ مرحله `Backend_Core_Gemini.md` هم‌تراز است:

| موج انتشار (PO Release) | نگاشت به `CODEX.md` | نگاشت به `Backend_Core_Gemini.md` | قابلیت‌های تحویلی و ارزش قابل آزمون |
|---|---|---|---|
| **فاز ۱: MVP هسته، داده و امنیت** *(بنیاد غیرقابل‌چشم‌پوشی)* | مراحل ۱ و ۲ (`CODEX.md`) | `STAGE 00` (تحلیل نیاز)، `STAGE 01` (Core/Registry/Flags/Health)، `STAGE 02` (Docker/Nginx)، `STAGE 03` (Config/Secrets)، `STAGE 04` (DB/Alembic)، `STAGE 05` (Security/CORS/Audit)، `STAGE 06` (Auth/OTP/RBAC/MFA)، `STAGE 07` (Redis Cache/Control)، `STAGE 13` (بخش هسته پنل ادمین) | بالا آمدن هسته بدون ماژول تجاری؛ `/health/live`, `/health/ready`, `/config`؛ جداسازی PostgreSQL (owner/migrator/runtime)؛ Redis دوگانه با ACL؛ ثبت‌نام، ورود وب (`__Host-rt` + CSRF) و بومی (`/auth/native/*`)، چرخش refresh و تشخیص reuse؛ ورود ادمین با TOTP MFA (`__Host-admin-rt`)؛ تک‌مالکیت CORS؛ APIهای ادمین کاربران، نقش‌ها، ممیزی و تنظیمات |
| **فاز ۲: عملیات ناهمگام، ارتباطات، مدیریت فایل و پرداخت عمومی** *(هسته عملیاتی محصول)* | مراحل ۳ و ۴ (`CODEX.md`) | `STAGE 08` (Outbox/Inbox/Jobs/Scheduler)، `STAGE 09` (Notifications: SMS.ir & SMTP)، `STAGE 11` (Storage / File Manager)، `STAGE 12` (Realtime WebSocket)، `STAGE 10` (Payment Intents & Reconciliation)، `STAGE 13` (بخش اعلان، پرداخت، عودت، فایل ادمین) | پردازشگر رویداد با Outbox/Inbox و DLQ؛ ارسال OTP و اعلان از SMS.ir (`/send/verify` + نرمال‌سازی ارقام فارسی/عربی) و SMTP TLS با حالت mock/sandbox/live؛ ماژول مدیریت فایل خصوصی (آپلود مستقیم، تایید، اسکن، دانلود امضاشده و الحاقات V4.1+)؛ WebSocket با بلیط تک‌مصرف، `seq` و بازپخش ۱۵ دقیقه‌ای؛ پرداخت عمومی با `POST /internal/intents`، سه آداپتور زرین‌پال V4، زیبال و نکست‌پی (تبدیل ریال/تومان و مهلت ۱۰/۲۰ دقیقه‌ای)، تطبیق خودکار و عودت دومرحله‌ای با MFA |
| **فاز ۳: اکوسیستم، هوش مصنوعی، تاب‌آوری و تحویل سازمانی** *(بلوغ تولیدی)* | مراحل ۵ و ۶ (`CODEX.md`) | `STAGE 14` (API Bridge)، `STAGE 15` (Read-Only MCP)، `STAGE 16` (AI Gateway + HITL)، `STAGE 17` (Knowledge & RAG)، `STAGE 18` (Observability)، `STAGE 19` (Backup & PITR DR)، `STAGE 20` (CLI `create-app`)، `STAGE 21` (Frontend Docs)، `STAGE 22` (Testing Suite)، `STAGE 23` (Performance)، `STAGE 24` (Final Review & `11. FINAL DELIVERY`) | پیوند بین‌محصولی پیش‌فرض‌بسته با mTLS و گرنت لغوپذیر؛ سرور `/mcp` با ۱۰ ابزار خواندنی `MCP.json` و OAuth/PKCE؛ دروازه اختیاری AI با بودجه اتمیک، fallback و تایید انسانی (`HITL`)؛ پایپ‌لاین RAG با `pgvector` و کنترل ACL قبل/بعد از بازیابی؛ پروفایل سبک/کامل Prometheus/Grafana/OTel؛ بکاپ رمزنگاری‌شده pgBackRest با مانور PITR؛ ابزار کامل `cli.py`؛ مستندات فرانت‌اند و بسته‌های تست/بار/بازبینی نهایی |

**نکته حاکمیتی اولویت‌بندی**: ماژول‌های فاز ۳ (`AI Gateway`، `MCP`، `Bridge`، `Knowledge`) به صورت ذاتی اختیاری‌اند (`AI_ENABLED=false`, `MCP_ENABLED=false`, `BRIDGE_ENABLED=false`) و تا زمانی که فازهای ۱ و ۲ بدون باگ هم‌زمانی یا شکاف مالی تایید نشوند، مجوز فعال‌سازی در محیط تولید ندارند.

#### د) تحلیل شکاف‌های محصولی، شاخص‌های کلیدی عملکرد (KPI/SLO) و معیارهای پذیرش

بررسی متقاطع `Foundation.md`، `Implementation.md`، `Operations.md`، `Admin.md`، `AI_Bridge.md`، `contracts/MCP.json`، `contracts/OpenAPI.json` و `Backend_Core_Gemini.md` (به‌ویژه مراحل `STAGE 21` تا `STAGE 24` و بخش `11. FINAL DELIVERY`) شکاف‌های محصولی زیر را در Backlog فعلی نسخه ۴ آشکار می‌سازد که باید پیش از یا هم‌زمان با پیاده‌سازی نهایی بسته شوند:

1. **فقر شدید قرارداد File Manager (`STAGE 11` و `OpenAPI.json`)**: قرارداد فعلی تنها ۴ عملیات (`post_files_upload_url`, `post_files_id_confirm`, `get_files_id`, `delete_files_id`) و ۲ شمای حداقلی (`Upload`, `File` با `additionalProperties: false` و صرفاً فیلدهای `id`, `url`, `expires_at`) دارد؛ فهرست‌گیری فایل‌ها، پوشه‌بندی، متادیتای کامل، تغییر نام/جابجایی، سهمیه‌ها، آپلود چندبخشی، نسخه‌بندی، بازیابی سطل زباله و پنل قرنطینه ادمین همگی غایب‌اند (تفصیل کامل در فصل ۱۷).
2. **ناهمخوانی سقف صفحه‌بندی (`MAX_PAGE_SIZE=100` در برابر `999`)**: `Foundation.md` §3 و `Clients.md` §1 سقف مجاز `limit` را ۱۰۰ تعیین کرده‌اند و ۵ مسیر `/admin/{users,audit,notifications,payments,refunds}` نیز `maximum: 100, default: 20` دارند؛ اما در `OpenAPI.json` و `contracts/MCP.json` دو عملیات `get_admin_jobs` و `post_knowledge_search` مقدار `maximum: 999` (بدون `default`) دارند که ریسک فشار حافظه و ناهماهنگی فرانت‌اند را ایجاد می‌کند و باید در فاز هم‌ترازی قرارداد (`STAGE 21`) به ۱۰۰ اصلاح و بازتاب داده شود.
3. **کانال `push` بدون قرارداد ثبت دستگاه (`STAGE 09` و `OpenAPI.json`)**: مسیر `POST /internal/notifications` مقدار `channel: "push"` را مجاز می‌داند و `Implementation.md` به «ثبت دستگاه معتبر» اشاره دارد، اما هیچ endpointای برای ثبت/لغو توکن دستگاه (`FCM`/`APNs`) در `OpenAPI.json` تعریف نشده است. تا افزوده‌شدن قرارداد ثبت دستگاه، در فاز ۲ باید قابلیت `push` پشت پرچم `PUSH_ADAPTER_ENABLED=false` غیرفعال بماند و خطای شفاف بازگرداند.
4. **جریان فعال‌سازی اولیه TOTP / Passkey ادمین (`STAGE 06` و `Admin.md`)**: `Admin.md` دریافت کد TOTP را در `POST /admin/auth/mfa` الزامی می‌کند اما راه‌اندازی اولیه (Enrollment) و بازیابی را خارج از باند (Out-of-Band / CLI) واگذار کرده است. از منظر مالک محصول، برای خودخدمت‌رسانی امن تیم عملیات، وجود دستور رسمی `cli.py` برای تولید/بازنشانی MFA ادمین (در فاز ۱) و مسیر اختصاصی تاییدشده برای چرخش TOTP/Passkey (در فاز بعدی) الزامی است.
5. **مدیریت رجیستری مدل‌ها و نسخه‌بندی پرامپت‌ها (`STAGE 16` و `OpenAPI.json`)**: دستورالعمل `STAGE 16` به «Model registry»، «Prompt versioning» و «Provider health checks» تصریح دارد، حال آنکه `OpenAPI.json` تنها `/ai/runs`، `/ai/usage` و `/admin/ai/proposals` را شامل می‌شود و مسیرهای `/admin/ai/models` و `/admin/ai/prompts` یا `task` enum مشخص (۴ مقدار `AI_Bridge.md` در برابر `string` آزاد در `OpenAPI.json`) تعریف نشده‌اند.
6. **تعارض RPO/RTO بین سند پایه و راهنمای عملیات (`STAGE 19`)**: هدف آزمایشی RPO ۲۴ ساعت / RTO ۴ ساعت در `Foundation.md` §10 با استاندارد تولیدی RPO ≤ ۵ دقیقه / RTO ≤ ۶۰ دقیقه در `Operations.md` §4 مغایرت دارد که برای هر محصول دارای پرداخت زنده، معیار `Operations.md` ملاک قطعی Go-Live است.
7. **دو عملیات بی‌برچسب WebSocket (`OpenAPI.json`)**: عملیات `stream_ticket` و `admin_stream_ticket` فاقد `tags` در `OpenAPI.json` هستند و تفکیک `tags: ["panel"]` در برابر `x-module: "billing"` در پرداخت‌های ادمین برای تولید کلاینت خودکار (`STAGE 21`) نیازمند مستندسازی شفاف در کاتالوگ API است.

**شاخص‌های کلیدی عملکرد (KPI/SLO) و دروازه‌های پذیرش (Go/No-Go Gates)**:

| دسته معیار | شاخص / هدف کمی (مرجع) | دروازه پذیرش Go/No-Go (مراحل `STAGE 22–24`) |
|---|---|---|
| **کارایی خواندن و نوشتن (`STAGE 23`)** | Read API `P95 < 200ms` (`P99 < 600ms`)؛ Write داخلی `P95 < 400ms` | اندازه‌گیری مستند با بار ۱۰/۵۰/۱۰۰ کاربر هم‌زمان (ترکیب ۷۰/۲۰/۱۰) روی محیط ایزوله؛ رد هرگونه ادعای اندازه‌گیری‌نشده |
| **ارتباط بلادرنگ (`STAGE 12, 23`)** | انتشار از commit تا کلاینت `P95 < 1s` | آزمون `sync_required` روی ازدست‌رفتن `seq`، قطع Redis و اتصال مجدد وب‌سوکت |
| **صحت مالی و ایزوله‌سازی (`STAGE 10, 22`)** | **۰** اثر مالی تکراری، **۰** موجودی منفی، **۰** نشت بین‌اپلیکیشنی | عبور ۱۰۰٪ تست‌های mock سه درگاه (مبلغ یکسان، callback تکراری/مفقود، race تایید، تایم‌اوت نکست‌پی و عودت دوامضایی) و تست دو fixture مستقل |
| **تاب‌آوری و بازیابی (`STAGE 19`)** | `RPO ≤ 5m`، `RTO ≤ 60m` (محیط مالی)؛ دسترسی ماهانه هدف `99.9%` | اجرای موفق تست بازیابی PITR با `pgBackRest` در شبکه ایزوله + تطبیق رسیدها + ابطال نشست/OTP قدیمی |
| **هوش مصنوعی و RAG (`STAGE 15–17`)** | **۰** نشت سند غیرمجاز، **۰** عبور تزریق پرامپت، `AI_UNAVAILABLE 503` بدون افت هسته | اجرای ارزیابی فارسی روی مجموعه تست ثابت، تایید نبود ابزار تغییردهنده در MCP، و اعتبارسنجی `digest`+MFA در `HITL` |
| **تطابق تحویل نهایی (`11. FINAL DELIVERY`)** | پوشش کامل آرتیفکت‌ها، انطباق قرارداد OpenAPI با V4، نبود mock در مسیر تولید | گزارش نهایی پوشش (`IMPLEMENTATION_MATRIX.md`)، دستورالعمل راه‌اندازی PowerShell ویندوز، نبود کلید یا سرویس واقعی در کد، و خلاصه فارسی ≤ ۲۰۰ کلمه برای هر بسته تحویلی |

---

### ۱۶.۳ تحلیل معمار ارشد AI Agent و هوش مصنوعی (Senior AI Agent & AI Architect)

این تحلیل از منظر طراحی سیستم‌های عامل‌محور (Agentic Systems)، حاکمیت ابزارها، امنیت خط لوله RAG و قابلیت‌های چندمحصولی هوش مصنوعی در بسته V4 (`AI_Bridge.md`، `contracts/MCP.json`، `contracts/OpenAPI.json`، `contracts/Routes.md`، `Implementation.md`، `Admin.md`، `Operations.md`، `CODEX.md` و بخش‌های `02`، `03`، `08`، `09`، `10`، `11` و `STAGE 14` تا `STAGE 17` و `STAGE 22` در `docs/Backend_Core_Gemini.md`) تدوین شده است. اصل بنیادین معماری آن است که لایه هوش مصنوعی به‌صورت کاملاً اختیاری (`AI_ENABLED=false`، `MCP_ENABLED=false`، `BRIDGE_ENABLED=false` در پیش‌فرض) عمل کند و هیچ وابستگی معکوسی بر مسیرهای حیاتی هسته (هویت، پرداخت، outbox و پشتیبان‌گیری) تحمیل ننماید.

#### الف) معماری سه‌مسیره هوش مصنوعی و یکپارچه‌سازی (`AI_Bridge.md` و `STAGE 14` تا `STAGE 17`)

در `AI_Bridge.md` و `README_FA.md`، برای دسترسی به یک قابلیت واحد در هسته سه مسیر متمایز تعریف شده است که تفکیک مرزی آن‌ها مانع دور زدن سیاست‌های دسترسی (Policy Bypass) می‌شود:

| مسیر فراخوانی | بازیگر و زمینه اجرا | مکانیزم انتقال و قرارداد | مرز اعتماد و کنترل سیاست |
|---|---|---|---|
| **مسیر ۱: رابط قطعی سرویس (Deterministic Service Interface)** | درون یک استقرار: فراخوانی مستقیم `service.py`؛ بین دو استقرار مستقل: کلاینت سرویس مجاز از طریق REST + رویداد `outbox` | رابط داخلی پایتون یا فراخوانی REST با توکن `service` (`x-access: service`) و `Idempotency-Key` | بدون مدل زبانی؛ بررسی قطعی مالکیت، schema و قیدهای DB در `service.py` پیش از commit |
| **مسیر ۲: دستیار داخلی (Internal Assistant Tool Dispatch)** | عامل/دستیار داخلی (`POST /ai/runs` و `POST /admin/ai/runs`) در `STAGE 16` | انتخاب ابزار مجاز از رجیستری داخلی بر اساس نیت کاربر و فراخوانی همان لایه `service.py` و کنترل‌های REST | بدون SQL آزاد، shell، URL دلخواه یا دسترسی به راز؛ محدودیت `AI_MAX_STEPS=4`، `AI_TOOL_LIMIT=6` و `AI_TIMEOUT_SEC=45` |
| **مسیر ۳: مصرف‌کننده AI خارجی (`/mcp`)** | کلاینت‌های MCP بیرونی از طریق Streamable HTTP در `STAGE 15` | پروتکل JSON-RPC شامل `initialize` ← `initialized` ← `tools/list` ← `tools/call` مطابق `contracts/MCP.json` | خارج از شمارش ۸۵ عملیات HTTP در `OpenAPI.json`؛ فقط ۱۰ ابزار خواندنی با OAuth 2.1 + PKCE و scope `read:{operationId}` |

**نکته کلیدی همگرایی منطق:** مطابق `Implementation.md` و `STAGE 15`، منطق دامنه نباید بین HTTP REST، worker، دستیار داخلی و `/mcp` تکثیر شود. سرور MCP و AI Tool Dispatcher باید صرفاً آداپتورهای نازکی (Thin Adapters) بر فراز همان لایه `service.py` و `policy.py` باشند تا تغییر یک قانون دسترسی یا اعتبارسنجی در یک نقطه، هر سه مسیر را هم‌زمان پوشش دهد. همچنین در طراحی چندمحصولی (`Foundation.md` §1)، هیچ جدول یا ایندکس برداری مشترکی میان محصولات وجود ندارد و پیوند بین‌محصولی صرفاً از طریق مسیر کنترل‌شده API Bridge (`STAGE 14`) مجاز است.

#### ب) معماری API Bridge و تفویض اختیار امن (`STAGE 14`)

در اکوسیستم چندمحصولی که $N$ استقرار مستقل FastAPI/PostgreSQL وجود دارد، برقراری ارتباط کنترل‌شده بین محصولات بر پایه مدل **بسته به‌صورت پیش‌فرض (Default-Deny)** در `AI_Bridge.md` و `STAGE 14` تعریف شده است:

1. **رجیستری استقرارها و ممنوعیت SSRF:** اپراتور در رجیستری داخلی، شناسه استقرار، میزبان HTTPS تأییدشده، کلید عمومی، `audience`، مالک و محیط (`BRIDGE_TRUSTED_ISSUERS`) را ثبت می‌کند. هیچ کاربر یا عامل هوش مصنوعی حق ندارد نشانی شبکه یا میزبان مقصد را به‌عنوان آرگومان ابزار وارد کند. میان $N$ محصول، هیچ پیوند پیش‌فرضی برقرار نیست.
2. **کانال کنترل mTLS و پیوند یک‌طرفه (`grants`):** مدیر محصول مبدأ با `POST /admin/connections` (`target`، `scopes`، `expires_at` و `Idempotency-Key`) درخواست برقراری پیوند می‌دهد (مقدار `source` فقط از تنظیمات استقرار خوانده می‌شود و قابل جعل در بدنه نیست). درخواست امضاشده از طریق صف کنترل با **TLS متقابل (mutual-TLS)**، شناسه یکتا و انقضا به پنل خصوصی مقصد منتقل می‌شود. مدیر مقصد درخواست‌های ورودی را در `GET /admin/connections` مشاهده و با **MFA** (`code` در بدنه `POST /admin/connections/{id}/accept`) تأیید می‌کند. مجوز کاملاً **یک‌طرفه** است و مرجع حقیقت فعال‌بودن پیوند، **طرف مقصد** است. لغو پیوند از طریق `DELETE /admin/connections/{id}` در هر دو طرف قابل انجام است و در حالت عدم قطعیت (مثلاً قطع کانال کنترل یا ابهام انقضا) درخواست باید رد (Fail-Closed) شود.
3. **توکن سرویس ۵ دقیقه‌ای و منع عبور JWT کاربر:** برای فراخوانی مجاز، صادرکننده مورد اعتماد با `client_credentials` توکن سرویس (`securitySchemes.service`) با عمر حداکثر **۵ دقیقه**، `audience` اختصاصی مقصد، `scope` حداقلی و شناسه سرویس صادر می‌کند. **انتقال مستقیم JWT کاربر مبدأ به سرویس مقصد اکیداً ممنوع است.** هویت کاربر تنها در صورت نیاز و با **تفویض اختیار معتبر (Delegation)** همراه با نگاشت رضایت‌داده‌شده در مقصد منتقل می‌شود. همچنین تساوی شماره موبایل یا ایمیل بین دو محصول هرگز مجوز استنتاج هویت واحد نیست و **نقش مدیریتی محلی مقصد هرگز از نقش مبدأ استنباط نمی‌شود.**
4. **اجرای تک‌تجزیه‌ای `/bridge/invoke` و سقف ۱۶ کیلوبایت:** در زمان اجرا، فهرست ابزارهای مجاز هر پیوند با `GET /bridge/tools` (فقط نام‌های مجاز بر اساس اشتراک امکانات فعال و پیوند) استعلام می‌شود. در `POST /bridge/invoke` با بدنه `{"grant_id": "...", "tool": "...", "arguments_json": "..."}` و هدر `Idempotency-Key`:
   - رشته `arguments_json` باید **دقیقاً یک بار** parse شود (جلوگیری از Double-Parsing / JSON Smuggling)، سقف حجم **۱۶ KiB** رعایت شود، کلیدهای تکراری JSON رد شوند و تطبیق سخت‌گیرانه با JSON Schema ابزار (`additionalProperties: false`) انجام گیرد.
   - پیش از هر فراخوانی، شش شرط هم‌زمان در مقصد بازبینی می‌شوند: فعال‌بودن ماژول در مقصد، وضعیت `active` پیوند (`Grant.state`) و عدم انقضا، مطابقت `scope` توکن سرویس، سیاست مقصد، مالکیت منبع و محدودیت داده. خروجی نیز در قالب `Result` شامل `request_id` و `data_json` پالایش‌شده بازمی‌گردد.
5. **شکاف قراردادی شناسایی‌شده در `Grant`:** در `contracts/OpenAPI.json`، اسکیمای `Grant` تنها فیلدهای `{id, source, target, scopes, expires_at, state}` دارد، در حالی که `Implementation.md` وجود `version`، شناسه مشترک و امضای طرفین روی موجودیت `grants` را الزامی می‌داند. افزودن `version` (برای قفل خوش‌بینانه و ردیابی ممیزی) در مدل داده داخلی و هماهنگ‌سازی آن در نسخه V4.1 ضروری است.

#### ج) تحلیل کامل سرور MCP خواندنی (`contracts/MCP.json` و `STAGE 15`)

سرور `/mcp` از طریق Streamable HTTP و با تکیه بر SDK رسمی MCP (`STAGE 05` و `STAGE 15`) پیاده‌سازی می‌شود و در نسخه V4 دقیقاً **۱۰ ابزار فقط‌خواندنی** را در `contracts/MCP.json` عرضه می‌کند که ۱۰۰٪ آن‌ها با `operationId`های معتبر در `contracts/OpenAPI.json` متناظر هستند:

| نام ابزار (`operationId`) | سطح دسترسی OpenAPI (`x-access` / `x-permission`) | ورودی در `MCP.json` | الزامات انطباق، محدودیت و ایمن‌سازی آداپتور MCP |
|---|---|---|---|
| `get_config` | `public` | `{}` | بازگرداندن تنظیمات عمومی محصول (`Config`: `app_id`, `modules`, `auth_mode`, `channels`, `currency`, `providers`)؛ فاقد راز یا کلید داخلی. |
| `get_payments_providers` | `public` | `{}` | بازگرداندن فهرست درگاه‌های فعال و سالم (`[{id, name}]`). |
| `get_ai_usage` | `user` | `{}` | مستلزم نشست/توکن کاربر معتبر در نشست MCP؛ محدود به سهمیه همان کاربر (`Usage`). |
| `get_admin_ai_usage` | `admin` / `get_admin_ai_usage` | `{}` | فقط برای مدیر احرازشده همان محصول با مجوز دقیق `get_admin_ai_usage`. |
| `get_admin_ops_health` | `admin` / `get_admin_ops_health` | `{}` | فقط مدیر مجاز؛ بازگرداندن `Ops` (`health`, `backup_age_seconds`, `queue_lag_seconds`, `incidents`) بدون جزئیات توپولوژی داخلی. |
| `get_admin_ops_metrics` | `admin` / `get_admin_ops_metrics` | `{}` | فقط مدیر مجاز؛ بازگرداندن متریک‌های کم‌کاردینالیته (`Metric[]`). |
| `get_intents_id_status` | `user` | `{"id": string}` | کنترل مالکیت قطعی `intent_id`؛ **برجسته‌سازی سیاست پالایش:** طبق `AI_Bridge.md` §5 خروجی باید فقط وضعیت و مرجع **ماسک‌شده** باشد (حذف/ماسک فیلدهای حساس `Payment` مانند `redirect_url` یا `reference` کامل). |
| `get_admin_jobs` | `admin` / `get_admin_jobs` | `{"cursor"?: string, "limit"?: int [1..999]}` | فقط مدیر مجاز؛ اعمال سقف واقعی `MAX_PAGE_SIZE=100` (نگاه کنید به تحلیل تعارض زیر). |
| `get_admin_flags` | `admin` / `get_admin_flags` | `{}` | فقط مدیر مجاز؛ نمایش وضعیت `Flag[]` محصول بدون امکان تغییر. |
| `post_knowledge_search` | `user` | `{"query": string, "limit": int [1..999]}` | جستجوی خواندنی دانش؛ اعمال اجباری ACL پیش و پس از بازیابی + **تزریق داخلی `Idempotency-Key`**. |

**مکانیزم احراز هویت و پروتکل Streamable HTTP:**
- جریان اتصال دقیقاً شامل دست‌تکان `initialize` (مذاکره نسخه پروتکل و قابلیت‌ها)، اعلان `initialized`، کشف ابزار با `tools/list` و اجرا با `tools/call` است.
- در سطح HTTP، مسیر `/mcp` به‌عنوان یک OAuth 2.1 Resource Server عمل می‌کند: اعتبارسنجی توکن Bearer با `audience` اختصاصی MCP، پشتیبانی از کلاینت عمومی با Authorization Code + **PKCE**، بررسی سخت‌گیرانه هدر `Origin` در برابر `MCP_ALLOWED_ORIGINS` (ممانعت از DNS Rebinding / CSRF) و الزام HTTPS. نشست MCP هرگز جایگزین احراز هویت کاربر یا مدیر در هسته نیست.
- **محدوده دسترسی (`read:{operationId}`):** هر ابزار متناظر با scope به شکل `read:{operationId}` است (مثلاً `read:post_knowledge_search`). ابزارهایی که کاربر/کلاینت مجوز یا اسکوپ آن را ندارد باید هم از پاسخ `tools/list` **حذف شوند** و هم در صورت فراخوانی مستقیم در `tools/call` با خطای مجوز رد شوند.

**محدودیت‌های مطلق (Hard Bans) و ناهمخوانی‌های قراردادی کشف‌شده در MCP:**
1. **عدم تطابق هدر `Idempotency-Key` در `post_knowledge_search`:** در `contracts/OpenAPI.json`، مسیر `POST /knowledge/search` هدر `Idempotency-Key` را `required: true` تعریف کرده است، اما در `contracts/MCP.json` ورودی ابزار فقط `{query, limit}` دارد. بر اساس `AI_Bridge.md` §5، آداپتور MCP باید هنگام نگاشت `tools/call` برای `post_knowledge_search` یک `Idempotency-Key` دترمینستیک یا اختصاصی درخواست در لایه داخلی تزریق کند (بدون نیاز به ارسال آن از سوی LLM).
2. **تعارض سقف `limit` (`999` در برابر `100` و `5`):** در هر دو ابزار `get_admin_jobs` و `post_knowledge_search` در `MCP.json` و `OpenAPI.json`، مقدار `maximum: 999` ثبت شده است، در حالی که `Foundation.md` §3 و `Clients.md` §1 سقف صفحه‌بندی را `MAX_PAGE_SIZE=100` تعیین می‌کنند و `AI_Bridge.md` حداکثر شواهد RAG را **۵ شاهد بازرتبه‌بندی‌شده** می‌داند. بنابراین آداپتور سرویس و MCP باید پیش از اجرا سقف مؤثر را clamp کنند (`min(limit, 100)` برای `get_admin_jobs` و سقف ۵ شاهد نهایی در `post_knowledge_search`، یا بازگرداندن خطای اعتبارسنجی صریح) و این ناهماهنگی در V4.1 در `OpenAPI.json` و `MCP.json` هم‌تراز شود.
3. **خلاء `outputSchema` در `MCP.json`:** در `AI_Bridge.md` §6 تصریح شده است که خروجی ابزار باید در قالب `content` و «در صورت تعریف ساختار خروجی، `structuredContent`» بازگردد؛ اما `contracts/MCP.json` فعلی فاقد فیلد `outputSchema` برای ۱۰ ابزار است. افزودن `outputSchema` منطبق با اسکیماهای `Config`، `Provider`، `Usage`، `Ops`، `Metric`، `Payment` (نسخه پالایش‌شده)، `JobPage`، `Flag` و `Answer` در گام تکمیلی (`STAGE 15` / `STAGE 21`) امکان اعتبارسنجی خروجی ساختاریافته و تولید `structuredContent` را کامل می‌کند.
4. **ممنوعیت‌های سخت‌گیرانه (Zero-Trust Boundaries):** سرور MCP مطلقاً اجازه افشای اجرای SQL دلخواه، اجرای shell، دسترسی به رازها و کلیدهای پیکربندی، خواندن/نوشتن آزادانه فایل‌ها، دور زدن مجوزهای پنل ادمین یا انجام هرگونه عملیات تغییردهنده (از جمله تراکنش مالی، تغییر نقش، تغییر flag و ایجاد/حذف رکورد) را ندارد.

#### د) معماری AI Gateway، مسیریابی مدل، بودجه و تأیید انسانی HITL (`STAGE 16`)

لایه `ai` (`POST /ai/runs`، `GET /ai/runs/{id}`، `POST /ai/runs/{id}/cancel`، `GET /ai/usage` در سمت کاربر و `POST /admin/ai/runs`، `GET /admin/ai/runs/{id}`، `GET /admin/ai/usage`، `GET /admin/ai/proposals`، `GET /admin/ai/proposals/{id}`، `POST /admin/ai/proposals/{id}/decision` در سمت مدیر) بر اساس الگوی غیرمسدودکننده (Non-blocking Async Run) و جداسازی کامل از پایداری هسته طراحی شده است:

1. **آداپتورهای اختیاری چندارائه‌دهنده و استقلال راه‌اندازی:** مطابق `STAGE 16`، آداپتورهای قابل پیکربندی برای **Gemini**، ارائه‌دهندگان **OpenAI-compatible**، **OpenRouter** و **Local model endpoints** پشتیبانی می‌شوند؛ اما وجود هیچ کلید مدل یا اتصال AI برای بالا آمدن هسته الزامی نیست. هر ارائه‌دهنده مسیر `AI_BASE_URL` تأییدشده و فایل راز مستقل `AI_API_KEY_FILE` دارد و `AI_PROVIDER_ALLOWLIST` مانع هدایت ترافیک به میزبان‌های ثبت‌نشده می‌شود. در تست‌ها و محیط توسعه نیز طبق بخش `10` سند `Backend_Core_Gemini.md`، استفاده از درخواست پولی واقعی بدون مجوز ممنوع و آداپتور Mock اجباری است.
2. **مسیریابی هوشمند (Model Router) و حریم خصوصی:** تنظیم `AI_MODEL_ROUTES` نگاشت `task` به مدل مجاز را انجام می‌دهد. Router پیش از ارسال، چهار فیلتر سخت اعمال می‌کند: **سطح محرمانگی داده** (در `AI_EXTERNAL_DATA=false` ارسال داده خصوصی به مدل بیرونی ممنوع است و فقط مدل محلی یا داده عمومی مجاز می‌شود)، **قابلیت فراخوانی ابزار/خروجی ساختاری**، **پشتیبانی از زبان فارسی** و **ظرفیت توکن** (`AI_MAX_INPUT=8192`، `AI_MAX_OUTPUT=1024` که متناسب با پنجره زمینه مدل کاهش می‌یابد). سپس انتخاب بر اساس کیفیت آزموده، تأخیر و هزینه انجام می‌شود.
3. **حسابداری اتمیک بودجه، تطبیق timeout و Fallback کنترل‌شده:**
   - مقدار صفر در `AI_DAILY_TOKENS` یا `AI_MONTHLY_COST_LIMIT` به معنای ممنوعیت مصرف پولی است.
   - پیش از تماس با مدل، سهمیه برآوردی در یک **تراکنش اتمیک** در PostgreSQL رزرو (`reserved`) می‌شود؛ پس از دریافت پاسخ، مصرف واقعی ثبت و مابقی رزرو آزاد می‌گردد.
   - در صورت **timeout** (`AI_TIMEOUT_SEC=45`)، مقدار مصرف نامعلوم به‌صورت رزرو معلق نگه داشته می‌شود تا از طریق تطبیق یا انقضای کنترل‌شده تعیین تکلیف شود و کاربر با تکرار درخواست نتواند از سقف بودجه عبور کند.
   - **Fallback** تنها میان مدل‌های هم‌سطح از نظر محرمانگی و سیاست داده و **بدون تکرار اثر جانبی ابزارها** مجاز است.
4. **جداسازی خطا (`503 AI_UNAVAILABLE`) و رویداد بلادرنگ سبک:** درخواست‌های `POST /ai/runs` و `POST /admin/ai/runs` با `Idempotency-Key` بلافاصله پاسخ `202` و شیء `Run` (در وضعیت آغازین `queued`) برمی‌گردانند. گذارهای وضعیت (`queued` ← `running` ← `waiting_approval` ← `done` | `failed` | `cancelled`) از طریق WebSocket صرفاً با رویداد سبک `ai.run.changed` شامل شناسه، نسخه و وضعیت اعلام می‌شوند و متن کامل پاسخ (`answer` و `evidence`) فقط از مسیر مجاز `GET` خوانده می‌شود (جلوگیری از نشت داده حساس در بافرهای pub/sub و حفظ قانون `AI_LOG_CONTENT=false`). هنگام قطع کامل همه مدل‌ها، سیستم با کد **`503 AI_UNAVAILABLE`** پاسخ می‌دهد و تمام سرویس‌های REST هسته بدون اختلال به کار خود ادامه می‌دهند.
5. **گردش کار تأیید انسانی (Human-in-the-Loop / HITL):** در نسخه V4 هیچ ابزار تغییردهنده خودکاری در دسترس مدل نیست؛ اقدامات حساس تنها به‌صورت یک پیش‌نویس داخلی (`Proposal`) تولید می‌شوند و اجرای `Run` در وضعیت `waiting_approval` متوقف می‌ماند. مدیر مجاز از `GET /admin/ai/proposals` و `GET /admin/ai/proposals/{id}` جزئیات `{id, action, target, digest, expires_at, state}` را بررسی می‌کند. ثبت تصمیم در `POST /admin/ai/proposals/{id}/decision` مستلزم هدر `Idempotency-Key`، کد **MFA** (`code`)، و تطابق دقیق **`digest` کانونیکال** همان نسخه است.
   - **مرز ممنوعیت مطلق:** تأیید انسانی صرفاً اجازه آزادسازی پیش‌نویس کنترل‌شده را می‌دهد. **انجام پرداخت، ارسال پیام به کاربران، تغییر نقش امنیتی و بازیابی پایگاه داده توسط AI مطلقاً ممنوع است.** رد، انقضا (`expires_at`) یا تغییر ورودی، تصمیم قبلی را بلافاصله باطل می‌کند.
6. **شکاف‌های قراردادی کشف‌شده بین `OpenAPI.json`، `AI_Bridge.md` و `STAGE 16`:**
   - **محدودنشدن `task` در OpenAPI:** در `AI_Bridge.md` فهرست `task` مجاز اولیه دقیقاً به ۴ مقدار `["summarize", "explain_metrics", "search_knowledge", "draft_report"]` محدود شده است، اما در `contracts/OpenAPI.json` (در هر دو مسیر `POST /ai/runs` و `POST /admin/ai/runs`) فیلد `task` به‌صورت `type: "string"` بدون `enum` تعریف شده است. باید در لایه Schema/Service فهرست مجاز `enum` اعمال و در V4.1 در OpenAPI ثبت شود.
   - **نبود Endpointهای رجیستری مدل، پرامپت و لغو مدیریتی:** در `STAGE 16` (`Backend_Core_Gemini.md`) پیاده‌سازی `Model registry`، `Prompt versioning` و `Provider health checks` الزامی شده است، اما `OpenAPI.json` هیچ مسیری برای `/admin/ai/models` یا `/admin/ai/prompts` ندارد. همچنین برای کاربر مسیر `POST /ai/runs/{id}/cancel` تعریف شده، اما معادل مدیریتی آن (`POST /admin/ai/runs/{id}/cancel`) و فهرست `GET /ai/runs` در قرارداد V4 غایب است که باید در نقشه V4.1 تکمیل شوند.

#### ه) معماری دانش، RAG و دفاع در برابر تزریق دستور (`STAGE 17` و `STAGE 22`)

خط لوله دانش (`x-module: knowledge`) روی `pgvector` در **پایگاه داده اختصاصی همان محصول** مستقر می‌شود تا جداسازی چندمحصولی در سطح فیزیکی DB حفظ گردد:

1. **دریافت، پردازش و قطعه‌بندی (Ingestion & Chunking):** ثبت سند از طریق `POST /knowledge/documents` با `file_id` و `Idempotency-Key` انجام می‌شود. Worker پس از بررسی تأیید فایل، استخراج متن، تشخیص زبان (پشتیبانی بومی فارسی/انگلیسی)، و قطعه‌بندی اولیه **۵۰۰ توکن با ۷۵ توکن همپوشانی (Overlap)** را اجرا کرده، بردار را با مدل `EMBEDDING_MODEL` (ابعاد `VECTOR_DIM` و برچسب `INDEX_VERSION`) محاسبه و در `pgvector` ذخیره می‌کند. هر قطعه (Chunk) به صورت تفکیک‌ناپذیر به **`file_id`، نسخه فایل، مالک، شماره صفحه، دامنه `ACL` و شناسه مدل** متصل است.
2. **جستجوی ترکیبی و کنترل دسترسی دو مرحله‌ای (Pre/Post ACL):** مسیر `POST /knowledge/search` جستجوی ترکیبی **واژگانی (Lexical/BM25/TSVector) + برداری (Vector Cosine/L2)** و سپس بازرتبه‌بندی (Reranking) را اجرا می‌کند و حداکثر **۵ شاهد (`excerpts`)** برمی‌گرداند. اگر شاهد معتبر یافت نشود، پاسخ استاندارد **«اطلاعات کافی نیست»** داده می‌شود (ممانعت از توهم یا حدس‌زنی). کنترل `ACL` و مالکیت باید **هم قبل از جستجوی برداری/واژگانی (Pre-retrieval filter در SQL)** و **هم پس از بازیابی پیش از تزریق به پرامپت (Post-retrieval verification)** اعمال شود و هیچ کش یا بردار مشترکی میان principalهای نامجاز وجود نداشته باشد.
3. **حذف سند و بازایندکس بدون توقف (Shadow Index):**
   - در `DELETE /knowledge/documents/{id}` ترتیب اتمیک حیاتی است: **ابتدا مجوز خواندن سند بسته شود** تا در حین حذف هیچ پرس‌وجوی هم‌زمانی به شواهد آن دسترسی نداشته باشد، سپس قطعات، بردارها و ورودی‌های کش مرتبط پاک شوند.
   - هنگام تغییر `EMBEDDING_MODEL` یا `VECTOR_DIM`، یک **ایندکس سایه (Shadow Index)** با `INDEX_VERSION` جدید ساخته می‌شود، پس از ارزیابی کیفیت و صحت کامل به‌صورت **اتمیک** جایگزین (`swap`) شده و امکان برگشت (`rollback`) به نسخه قبلی محفوظ می‌ماند.
4. **دفاع در برابر تزریق دستور غیرمستقیم (Indirect Prompt Injection) و متریک‌های ارزیابی فارسی (`STAGE 22`):**
   - طبق `AI_Bridge.md` و `STAGE 17`، تمامی متون بازیابی‌شده از فایل‌ها یا پاسخ ابزارها **داده غیرقابل‌اعتماد (Untrusted Data)** محسوب می‌شوند و در بلوک‌های ایزوله‌شده داده (با برچسب‌گذاری ساختاری متمایز از دستورالعمل سیستمی) به مدل تحویل داده می‌شوند. هیچ دستورالعمل نهفته در متن سند یا خروجی ابزار اجازه تغییر سیاست سیستم یا تحریک فراخوانی ابزار بعدی را ندارد.
   - برای پذیرش انتشار در `STAGE 22`، ارزیابی روی مجموعه ثابت سؤالات فارسی با معیارهای کمی اجباری است: **زمان تا اولین پاسخ (TTFT)**، **هزینه هر درخواست**، **تعداد فراخوانی ابزار**، **نرخ خطای schema**، **نرخ پاسخ بی‌مدرک (Ungrounded Rate)** و **نرخ رد مجوز**. وجود هرگونه نشت داده بین principalها، عبور از `scope` یا موفقیت تزریق دستور در تست فارسی مانع قطعی انتشار (Release Blocker) است.
   - همچنین در `OpenAPI.json`، اسکیمای `Answer` فعلاً فقط `{excerpts: string[], document_ids: string[]}` را برمی‌گرداند که برای ردیابی دقیق منبع در رابط کاربری (Citation)، ارتقای آن به آرایه ساختاریافته شامل `document_id`، `file_id`، `version`، `page` و `chunk_id` در V4.1 توصیه می‌شود.

#### و) حاکمیت اجرای عامل‌محور و اقتصاد توکن در `Backend_Core_Gemini.md` و `CODEX.md` (بخش‌های `03`، `08`، `09`، `10`، `11`)

بخش‌های `03`، `08`، `09`، `10` و `11` در `docs/Backend_Core_Gemini.md` به‌همراه `CODEX.md` یک پروتکل مهندسی عامل‌محور (Agentic Engineering Protocol) را برای پیاده‌سازی این پلتفرم در محیط‌های Antigravity/Codex تعریف می‌کنند که از منظر معماری AI شایسته نقد و نظام‌مندسازی دقیق است:

1. **معماری آرتیفکت‌های وضعیت و پیشگیری از Drift عامل‌ها (بخش `03` و `08`):** نگهداری ۱۱ فایل مدیریتی (`GEMINI.md`، `TASK.md`، `IMPLEMENTATION_PLAN.md`، `IMPLEMENTATION_MATRIX.md`، `ARCHITECTURE.md`، `DECISIONS.md`، `PROGRESS.md`، `TEST_RESULTS.md`، `KNOWN_ISSUES.md`، `RESUME.md`، `WALKTHROUGH.md`) حافظه بیرونی پایدار برای جلسات متوالی عامل ایجاد می‌کند. ماشین وضعیت ۶ حالته در `IMPLEMENTATION_MATRIX.md` (`NOT_STARTED` ← `IN_PROGRESS` ← `IMPLEMENTED` ← `VERIFIED` همراه با `BLOCKED` و `EXTERNAL_VERIFICATION_REQUIRED`) با **قاعده طلایی `VERIFIED` فقط پس از تست موفق واقعی**، جلوی ادعای کاذب اتمام کار توسط LLM را می‌گیرد. همچنین هماهنگی چندعاملی با **مالکیت فایل کاملاً مجزا (Disjoint File Ownership)** و بازبینی متمرکز معماری/امنیت، تداخل نوشتن را صفر می‌کند.
   - *نقد معماری:* نگهداری هم‌زمان ۱۱ آرتیفکت در صورت نبود به‌روزرسانی اتمیک در پایان هر stage می‌تواند منجر به ناهماهنگی وضعیت (Status Drift) و مصرف توکن اضافی شود. راهکار پیشنهادی، تعیین `IMPLEMENTATION_MATRIX.md` و `RESUME.md` به‌عنوان منبع حقیقت اصلی وضعیت و تولید/به‌روزرسانی خودکار `PROGRESS.md` و `TASK.md` در پایان هر مرحله است.
2. **اقتصاد توکن و خوانش کراندار (بخش `09` و `02`):** بارگذاری کامل `contracts/OpenAPI.json` (۵٬۹۴۸ خط) در هر چرخه استدلال عامل، پنجره زمینه (Context Window) را به‌سرعت اشباع کرده و دقت بازیابی مدل را کاهش می‌دهد. دستورالعمل استفاده از `contracts/Routes.md` (فقط ۸۹ خط برای ۸۵ عملیات) به‌عنوان شاخص سبک (Lightweight Route Index) و خواندن برشیِ بخش‌های مرتبط از `OpenAPI.json` همراه با ساختار `RESUME.md` (شامل مرحله جاری، آخرین مرحله تکمیل‌شده، فایل‌های تغییریافته، موانع، آخرین فرمان تست موفق و اقدام دقیق بعدی)، مصرف توکن جلسه جدید را به حداقل رسانده و نیاز به تحلیل مجدد کل مخزن را از بین می‌برد.
3. **گاردریل‌های ایمنی، استراتژی Mock-First و مرز تحویل نهایی (بخش `10` و `11` و `CODEX.md`):** الزام به اجرای واقعی ولی با آداپتورهای Mock جداگانه هنگام نبود اعتبارنامه خارجی (عدم ارسال پیامک، ایمیل، تراکنش مالی یا فراخوانی پولی AI در توسعه)، ثبت نیاز به تأیید خارجی در `EXTERNAL_VERIFICATION_REQUIRED`، و محدودیت گزارش نهایی فارسی به حداکثر ۲۰۰ کلمه با ارقام اندازه‌گیری‌شده واقعی (بخش `11`)، انضباط عملیاتی بسیار بالایی ایجاد می‌کند. یادآوری حیاتی در فاز کنونی (تکمیل پیشنهاد و تحلیل پیش از پیاده‌سازی کد): مطابق قاعده **R4**، اجرای عملیاتی `STAGE 00` تا `STAGE 24` و تولید فایل‌های اجرایی `GEMINI.md` / `src/` در فاز طراحی و مستندسازی فعلی متوقف و موکول به فاز پیاده‌سازی کد است تا مرز میان سند معماری و کد تولیدی کاملاً محفوظ بماند.

---

## ۱۷. مشخصات کامل ماژول مدیریت فایل (File Manager)

ماژول مدیریت فایل (`storage` / `File Manager`) مسئولیت نگهداری امن دارایی‌های خصوصی هر محصول، دریافت و تحویل با لینک امضاشده کوتاه‌عمر، پالایش و اسکن ضدبدافزار، مدیریت سهمیه و تأمین ورودی امن برای موتور دانش (`Knowledge/RAG`) را بر عهده دارد (`STAGE 11`، `STAGE 13` و `STAGE 17`).

### ۱۷.۱ ارزیابی وضعیت پایه نسخه ۴ و شکاف‌های موجود

بررسی دقیق `contracts/OpenAPI.json`، `contracts/Routes.md`، `Implementation.md`، `Foundation.md` §3 و `Operations.md` §1 نشان می‌دهد که قرارداد پایه V4 تنها حداقل چرخه آپلود و دانلود تک‌فایل را پوشش می‌دهد:

1. **عملیات موجود در `contracts/OpenAPI.json` (تعداد کل: ۴ عملیات با `x-module: "storage"`, `tags: ["storage"]`, `x-access: "user"`)**:
   - `post_files_upload_url` (`POST /files/upload-url`): نیازمند هدر `Idempotency-Key` و بدنه `{filename, content_type, size}` (`additionalProperties: false`)؛ خروجی شمای `Upload` (`{id, url, expires_at}` با `additionalProperties: false`).
   - `post_files_id_confirm` (`POST /files/{id}/confirm`): نیازمند هدر `Idempotency-Key` و پارامتر `id` (بدون بدنه در V4)؛ در `OpenAPI.json` v4.0.0 خروجی انحصاراً پاسخ `200` با شمای `File` (`{id, url, expires_at}` و `additionalProperties: false`) است و هیچ پاسخ `202` یا فیلد `scan_state` ندارد. بنابراین در حالت انطباق سخت‌گیرانه V4، `confirm` تنها پس از اسکن سنکرون موفق و رسیدن به `scan_state == clean` پاسخ `200 File` می‌دهد (در شکست/قرنطینه/تایم‌اوت خطای `422`/`403`/`503` بدون صدور URL)؛ جریان ناهمگام `202` + `scan_state` به‌عنوان توسعه قراردادی V4.1+ تعریف می‌شود.
   - `get_files_id` (`GET /files/{id}`): خروجی شمای `File` (`{id, url, expires_at}`).
   - `delete_files_id` (`DELETE /files/{id}`): نیازمند هدر `Idempotency-Key`؛ خروجی شمای `Ok`.
2. **تنظیمات و چرخه پایه در اسناد V4**:
   - `Foundation.md` §3 متغیرهای `STORAGE_DRIVER` (`local` یا `s3`)، `STORAGE_BUCKET` (`app-private`)، `SIGNED_URL_TTL_SEC` (`300`)، `S3_ENDPOINT`، `S3_REGION`، `S3_ACCESS_KEY_FILE` و `S3_SECRET_KEY_FILE` و محدودیت `MAX_BODY_BYTES=1048576` (همراه تصریح «برای آپلود مسیر جدا») را تعریف کرده است.
   - `Operations.md` §1 سیاست `STORAGE_CORS` را با مبدأ آپلود مجاز، متدهای `PUT/GET/HEAD`، هدرهای دقیق امضاشده و نمایش `ETag` الزامی کرده و ارسال کوکی یا `Authorization` اپ به URL آپلود/دانلود خارجی را ممنوع می‌داند.
   - `Implementation.md` چرخه «دریافت `upload-url` ← ارسال مستقیم امضاشده ← `confirm` ← بررسی اندازه، نوع و اسکن ← صدور URL کوتاه‌عمر توسط مالک» و ممنوعیت صدور لینک پیش از اسکن یا پس از حذف را مشخص کرده است.

**شکاف‌های بحرانی نسخه ۴ در مقایسه با نیازمندی‌های `STAGE 11`، `STAGE 13` و محصولات واقعی (۱۰ شکاف شناسایی‌شده)**:

| شماره | شکاف شناسایی‌شده در پایه V4 | اثر محصولی و فنی |
|---|---|---|
| ۱ | نبود فهرست‌گیری و جستجو (`GET /files`) | کاربر و اپراتور قادر به مشاهده فهرست فایل‌های خود با فیلتر و `cursor` نیستند. |
| ۲ | محدودیت شدید شمای `File` و `Upload` (`additionalProperties: false`) | شمای `File` فقط `{id, url, expires_at}` دارد؛ فقدان `filename`، `content_type`، `size_bytes`، `sha256`، `scan_state`، `version`، `folder_id` و `created_at` و نبود تفکیک «متادیتا» از «تولید لینک دانلود» در `GET /files/{id}`. |
| ۳ | نبود پوشه‌بندی و دسته‌بندی (`file_folders`) | عدم امکان سازمان‌دهی درختی یا فضای نام منطقی فایل‌ها در سطح کاربر و محصول. |
| ۴ | نبود عملیات ویرایش، تغییر نام و جابجایی (`PATCH /files/{id}`) | عدم پشتیبانی از به‌روزرسانی متادیتا، تغییر نام یا تغییر پوشه با قفل خوش‌بینانه `If-Match`. |
| ۵ | نبود کنترل نحوه تحویل دانلود و `Range` | نبود امکان درخواست لینک `inline` در برابر `attachment` یا پشتیبانی مستقیم استریم با `HTTP Range` برای فایل‌های صوتی/تصویری و اسناد بزرگ. |
| ۶ | نبود آپلود چندبخشی/قابل‌ادامه (`Multipart/Resumable`) | فایل‌های حجیم روی شبکه‌های ناپایدار موبایل (`Flutter`) در یک `PUT` ساده شکست می‌خورند. |
| ۷ | نبود نسخه‌بندی و سطل زباله/نگهداری (`Versions`, `Trash`, `Retention`, `Legal Hold`) | حذف اشتباهی غیرقابل بازگشت است و جایگزینی امن فایل با حفظ تاریخچه و `Legal Hold` مالی/حقوقی وجود ندارد. |
| ۸ | نبود سهمیه ذخیره‌سازی (`storage_quotas`) | نبود سقف مصرف هر کاربر یا محصول، مانع کنترل هزینه دیسک/S3 و جلوگیری از سوءمصرف می‌شود. |
| ۹ | نبود API ادمین مدیریت فایل و قرنطینه (`/admin/files*`, `/admin/storage/*`) | `STAGE 13` و اپراتور پشتیبانی/امنیت راهی برای مشاهده فایل‌های قرنطینه‌شده، تصمیم‌گیری MFA روی قرنطینه یا تنظیم سهمیه‌ها ندارند. |
| ۱۰ | نبود پل شفاف بین File Manager، `Outbox`/`WebSocket`، سرویس داخلی و `Knowledge/RAG` | وضعیت اتمام اسکن (`file.scanned` / `file.quarantined`) به کلاینت اعلام نمی‌شود و سرویس‌های داخلی/RAG قرارداد دسترسی مجاز فایل را ندارند. |

### ۱۷.۲ مدل دامنه، قابلیت‌های هسته‌ای و چرخه حیات فایل

برای رفع شکاف‌های فوق بدون شکستن سازگاری با نسخه ۴، مدل دامنه کامل ماژول `storage` با ۶ موجودیت هسته‌ای در پایگاه داده اختصاصی هر محصول طراحی می‌شود:

1. **جدول `file_folders` (پوشه‌ها و سلسله‌مراتب)**
   - فیلدها: `id` (UUID)، `owner_id` (UUID مالک یا null برای پوشه سیستمی اپ)، `parent_id` (خودارجاعی Nullable)، `namespace` (`user_private | app_shared | knowledge_source`)، `name` (محدود و پاک‌سازی‌شده)، `materialized_path` (یا `ltree` با ایندکس پیشوندی)، `depth` (سقف عمق پیش‌فرض ۱۰)، `deleted_at`، `version` (قفل خوش‌بینانه)، `created_at`، `updated_at`.
   - قید یکتایی `(owner_id, parent_id, lower(name)) WHERE deleted_at IS NULL`.

2. **جدول `files` (موجودیت اصلی فایل)**
   - فیلدها: `id` (UUID)، `folder_id` (FK به `file_folders` Nullable)، `owner_id` (UUID)، `namespace`، `filename` (پاک‌سازی‌شده بدون کاراکتر مسیر)، `extension`، `declared_content_type`، `detected_content_type` (استخراج‌شده از Magic Bytes)، `size_bytes` (`BIGINT >= 0`)، `sha256` (`CHAR(64)`)، `object_key` (مسیر تصادفی UUID خارج از web root)، `storage_driver` (`local | s3`)، `bucket`، `scan_state` (`pending_upload | uploaded | scanning | clean | quarantined | scan_failed`)، `visibility` (`private | shared_link | internal`)، `current_version` (`INT >= 1`)، `retention_until` (`TIMESTAMPTZ` Nullable)، `legal_hold` (`BOOLEAN DEFAULT false`)، `deleted_at` (`TIMESTAMPTZ` Nullable برای سطل زباله)، `metadata_json` (`JSONB` محدود به کلیدهای مجاز)، `version` (`INT` برای `If-Match`)، `created_at`، `updated_at`.
   - ایندکس‌های ترکیبی مطابق `Operations.md` §3: `(owner_id, deleted_at, created_at, id)`، `(folder_id, deleted_at, created_at, id)`، `(scan_state, updated_at)` و `(sha256, namespace)`.

3. **جدول `file_versions` (نسخه‌های تغییرناپذیر فایل)**
   - هر بار جایگزینی محتوای فایل یا بازیابی نسخه، رکورد تغییرناپذیر جدیدی با `(file_id, version_number)` یکتا، `object_key`، `s3_version_id` (در صورت وجود)، `size_bytes`، `sha256`، `scan_state`، `created_by` و `created_at` ثبت می‌شود. نسخه فعال از `files.current_version` اشاره می‌گیرد.

4. **جدول `file_shares` (اشتراک‌گذاری محدود و لینک امن)**
   - فیلدها: `id`، `file_id`، `created_by`، `share_type` (`principal | signed_link`)، `target_principal_id` (برای اشتراک داخلی با کاربر/نقش دیگر)، `token_digest` (HMAC-SHA256 توکن لینک در حالت `signed_link` — هرگز توکن خام ذخیره نشود)، `permission` (`read | download`)، `expires_at` (الزامی برای لینک عمومی)، `max_downloads`، `download_count`، `revoked_at`.

5. **جدول `storage_quotas` (سهمیه مصرف ذخیره‌سازی)**
   - فیلدها: `scope_type` (`app | user`)، `scope_id`، `soft_limit_bytes`، `hard_limit_bytes`، `used_bytes` (شامل فایل‌های داخل سطل زباله تا پیش از پاک‌سازی قطعی)، `reserved_bytes` (رزرو اتمیک در زمان `pending_upload`)، `max_file_count`، `used_file_count`، `updated_at`.
   - قاعده اتمیک: هنگام درخواست `upload-url` یا `multipart/initiate` مقدار `size` به صورت اتمیک در `reserved_bytes` قفل و کنترل می‌شود (`used_bytes + reserved_bytes + size <= hard_limit_bytes`). در `confirm` به `used_bytes` منتقل و در انقضای آپلود ناتمام یا حذف قطعی آزاد می‌گردد.

6. **جدول `file_derivatives` (مشتقات و پیش‌نمایش‌ها)**
   - نگهداری وضعیت تولید ناهمگام بندانگشتی (`thumb_sm`, `thumb_md`)، پیش‌نمایش PDF/تصویر و مرجع متن استخراج‌شده برای `Knowledge/RAG` با فیلدهای `file_id`, `version_number`, `kind`, `object_key`, `content_type`, `size_bytes`, `status` (`pending | ready | failed`).

**خط لوله امنیتی، اعتبارسنجی و چرخه حیات (Lifecycle & Security Pipeline)**:
- **انتزاع `StorageAdapter`**: پیاده‌سازی یکنواخت از طریق اینترفیس واحد (`LocalFilesystemAdapter` با مسدودسازی کامل Path Traversal و جلوگیری از اجرای فایل، و `S3CompatibleAdapter` سازگار با MinIO/AWS/Arvan). در محیط توسعه و تست از کانتینر MinIO یا آداپتور محلی ایزوله استفاده می‌شود.
- **آپلود مستقیم امضاشده (`Presigned PUT`) و چندبخشی (`Multipart`)**: ترافیک باینری مستقیماً میان کلاینت و S3/مسیر مجزای پراکسی تبادل می‌شود تا محدودیت `MAX_BODY_BYTES=1MB` در API اصلی (`Foundation.md` §۳) دور زده نشود. در `S3CompatibleAdapter`، URL امضاشده `SigV4` باید **حتماً مقدار دقیق `Content-Length == size` و `Content-Type` را در امضا قفل کند** تا امکان بارگذاری حجم بیشتر از مقدار رزروشده وجود نداشته باشد؛ در `LocalFilesystemAdapter` نیز همین کنترل از طریق `client_max_body_size` در Nginx و سقف امضاشده در توکن مسیر آپلود محلی (`POST /files/local-upload/{token}`) به ناحیه قرنطینه موقت اعمال می‌شود. برای فایل‌های بزرگ‌تر از آستانه پیکربندی (مثلاً > ۲۰ مگابایت) مسیر `multipart` فعال می‌شود.
- **تأیید و اعتبارسنجی (`confirm`)**:
  1. بررسی وجود شیء واقعی در ذخیره‌ساز و تطابق `size_bytes` واقعی (`stat_object`) با اندازه اعلام‌شده؛ در صورت مغایرت اندازه، درخواست با `422` رد، شیء برای پاک‌سازی فوری زمان‌بندی و `reserved_bytes` آزاد می‌شود. **نکته قراردادی V4**: در `OpenAPI.json` نسخه ۴، مسیرهای `/files/upload-url` (`additionalProperties: false`) و `/files/{id}/confirm` (بدون بدنه) هیچ فیلد `sha256` از کلاینت دریافت نمی‌کنند؛ بنابراین سرور در مرحله `confirm` مقدار **`SHA-256` واقعی جریان ذخیره‌شده را محاسبه و ثبت می‌کند** (تطبیق اختیاری با `sha256` یا `x-amz-checksum-sha256` ارسالی کلاینت به‌عنوان افزونه V4.1+ ارائه می‌شود).
  2. بازرسی `Magic Bytes` سرآیند فایل و انطباق با فهرست مجاز `MIME` و پسوند؛ رد انواع خطرناک (`application/x-executable`, HTML/SVG اجراپذیر در حالت غیرمجاز).
  3. اجرای اسکن ضدبدافزار (ClamAV یا آداپتور قابل تعویض؛ حالت mock در تست): در حالت سخت‌گیرانه V4 (فایل‌های سبک و داخل مهلت تایم‌اوت درخواست) اسکن سنکرون پیش از بازگرداندن `200 File` انجام می‌شود؛ در حالت ناهمگام V4.1+ (`202`) کار به صف `Worker` سپرده شده و کلاینت وضعیت را از `GET /files/{id}/metadata` یا WebSocket پیگیری می‌کند.
- **ماشین وضعیت اسکن و قرنطینه (`scan_state`)**:
  - `pending_upload` → `uploaded` (در `confirm`) → `scanning` → `clean` | `quarantined` | `scan_failed`.
  - **قانون طلایی مسدودسازی**: هر فایلی در هر وضعیتی غیر از `clean` مطلقاً اجازه صدور لینک دانلود (`get_files_id`, `download-url`, `shares`, `preview`) و ورود به `POST /knowledge/documents` را ندارد (`409 FILE_NOT_CLEAN` یا `423 FILE_QUARANTINED`).
- **تحویل امن و حذف دوسطحی**:
  - لینک دانلود کوتاه‌عمر (`SIGNED_URL_TTL_SEC=300`) همراه هدرهای `Content-Disposition` (مقدار `attachment` پیش‌فرض و نام فایل پاک‌سازی‌شده مطابق **RFC 5987**؛ مقدار `inline` صرفاً برای MIMEهای ایمن)، `X-Content-Type-Options: nosniff` و پشتیبانی از `HTTP Range` (کد `206 Partial Content`). برای تحویل هم‌مبدأ `inline` در `GET /files/{id}/content`، افزودن اجباری هدر **`Content-Security-Policy: sandbox`** برای مهار اسکریپت‌های نهفته الزامی است.
  - حذف پیش‌فرض (`DELETE /files/{id}`) **حذف نرم (Soft-Delete)** است که `deleted_at` را پر می‌کند، تمام لینک‌ها و اشتراک‌های فعال را فوراً باطل می‌نماید و فایل را به سطل زباله منتقل می‌کند. فایل‌های دارای `legal_hold=true` یا `retention_until > now()` قابل حذف قطعی نیستند (`409 LEGAL_HOLD_ACTIVE`). پاک‌سازی فیزیکی (`Purge`) تنها پس از انقضای دوره نگهداری سطل زباله توسط `Scheduler`، با پارامتر اختیاری `?permanent=true` روی `delete_files_id`، یا از مسیر اختصاصی V4.1+ (`POST /files/{id}/purge` با `If-Match` و `Idempotency-Key`) انجام و سهمیه آزاد می‌شود.
- **پاک‌سازی فایل‌های یتیم (Orphan GC) و رویدادهای `Outbox`**:
  - فایل‌هایی که در وضعیت `pending_upload` باقی بمانند پس از انقضای URL آپلود به‌صورت خودکار توسط `Scheduler` بسته و `reserved_bytes` آن‌ها آزاد می‌شود.
  - رویدادهای تراکنشی `file.uploaded`، `file.scanned`، `file.quarantined`، `file.versioned`، `file.deleted` و `file.purged` در `outbox` ثبت و از طریق `Redis Streams` به Worker دانش و `WebSocket` کلاینت (`ai/file` updates) ارسال می‌شوند.

### ۱۷.۳ قرارداد جامع API ماژول مدیریت فایل (پایه نسخه ۴ + الحاقات سازگار نسخه ۴.۱+)

اصل حاکم بر تکامل قرارداد این است که **هر ۴ عملیات موجود در `contracts/OpenAPI.json` نسخه ۴ بدون هیچ تغییر شکننده (Breaking Change)** حفظ شوند. با توجه به وجود `additionalProperties: false` در شماهای `Upload` و `File`، هیچ فیلد جدیدی به پاسخ `GET /files/{id}` یا `POST /files/upload-url` تزریق نمی‌شود؛ در عوض، تمام قابلیت‌های تکمیلی از طریق مسیرهای افزایشی (Additive) نسخه ۴.۱+ با پیشوند `/api/v1` ارائه می‌شوند.

#### الف) جدول ۱: قرارداد پایه نسخه ۴ (حفظ کامل سازگاری عقب‌رو با `OpenAPI.json` v4.0.0)

| `operationId` | متد و مسیر | `x-access` | هدرها / پارامترهای الزامی | ورودی / خروجی دقیق V4 و رفتار |
|---|---|---|---|---|
| `post_files_upload_url` | `POST /files/upload-url` | `user` | `Idempotency-Key` | ورودی: `{filename, content_type, size}` (`additionalProperties: false`؛ بدون `sha256` در V4) ← رزرو اتمیک سهمیه و صدور URL امضاشده مقید به `Content-Length == size` و `Content-Type` در قالب شمای `Upload` (`{id, url, expires_at}`) |
| `post_files_id_confirm` | `POST /files/{id}/confirm` | `user` | `Idempotency-Key` | بررسی مالکیت، تطابق اندازه واقعی (`422` و پاک‌سازی در مغایرت)، Magic Bytes، محاسبه و ثبت `sha256` سمت سرور (افزونه تطبیق `sha256` کلاینت مربوط به V4.1+ است). در **حالت سخت‌گیرانه V4** تنها پس از اتمام اسکن سنکرون AV با `scan_state == clean` پاسخ `200 File` (`{id, url, expires_at}`) برمی‌گردد (در شکست/قرنطینه/تایم‌اوت: `422`/`403`/`503` بدون صدور URL). بازگرداندن `202` + `scan_state` (با پیگیری از `GET /files/{id}/metadata` و `POST /files/{id}/download-url`) یک **توسعه قراردادی V4.1+** است. |
| `get_files_id` | `GET /files/{id}` | `user` | — | بررسی مالکیت یا اشتراک معتبر و `scan_state == clean` و `deleted_at IS NULL` ← صدور لینک امضاشده کوتاه‌عمر در قالب شمای `File` (`{id, url, expires_at}`) |
| `delete_files_id` | `DELETE /files/{id}` | `user` | `Idempotency-Key`؛ کوئری اختیاری `permanent: boolean = false` | بررسی مالکیت و نبود `legal_hold` ← در حالت پیش‌فرض (`permanent=false`) حذف نرم (`deleted_at`)، ابطال لینک‌ها و `file.deleted`؛ در `permanent=true` پاک‌سازی قطعی از سطل زباله و آزادسازی `used_bytes`؛ خروجی شمای `Ok` |

#### ب) جدول ۲: مسیرهای افزایشی کاربر و پوشه (نسخه ۴.۱+ — `x-module: storage`, `x-access: user`)

| `operationId` پیشنهادی | متد و مسیر | هدرها / پارامترها | توضیح قرارداد و رفتار |
|---|---|---|---|
| `get_files` | `GET /files` | `folder_id`, `q`, `mime_prefix`, `scan_state`, `trashed`, `cursor`, `limit` (`1..100`, پیش‌فرض `20`) | فهرست صفحه‌دار بر اساس `(created_at, id)` با خروجی `{items: FileMetadata[], next_cursor}` و رعایت اکید مالکیت/اشتراک |
| `get_files_id_metadata` | `GET /files/{id}/metadata` | `id`، هدر اختیاری `If-None-Match` | دریافت متادیتای کامل (`FileMetadata`: `id, folder_id, filename, content_type, size_bytes, sha256, scan_state, visibility, current_version, retention_until, legal_hold, version, created_at, updated_at`) بدون تولید URL دانلود، همراه با هدر `ETag` و پشتیبانی از `If-None-Match` اختیاری (پاسخ `304 Not Modified` در صورت تطابق) |
| `patch_files_id` | `PATCH /files/{id}` | `If-Match: "{version}"`, `Idempotency-Key` | تغییر نام (`filename`)، انتقال پوشه (`folder_id`)، تغییر `visibility` یا `metadata_json`؛ تعارض نسخه برمی‌گرداند `412 VERSION_CONFLICT` |
| `post_files_id_download_url` | `POST /files/{id}/download-url` | `Idempotency-Key` (الزامی)، بدنه `{disposition: "attachment"\|"inline", version?}` | تولید URL کوتاه‌عمر اختصاصی با کنترل نوع تحویل (`DownloadUrl`)؛ برای غیر `clean` برمی‌گرداند `409`/`423` |
| `get_files_id_content` | `GET /files/{id}/content` | هدر اختیاری `Range` | استریم مستقیم امن (در حالت `local` از طریق Nginx `X-Accel-Redirect` یا استریم کنترل‌شده) با `206 Partial Content`، `X-Content-Type-Options: nosniff`، `Content-Disposition` پاک‌سازی‌شده طبق RFC 5987 و **`Content-Security-Policy: sandbox`** در تحویل هم‌مبدأ `inline` |
| `post_files_multipart_initiate` | `POST /files/multipart/initiate` | `Idempotency-Key` | شروع آپلود چندبخشی `{filename, content_type, size_bytes, part_size_bytes, folder_id?}` با رعایت سقف S3 (`part_size_bytes >= 5 MiB` به‌جز قطعه آخر، حداکثر `10,000` قطعه)؛ بازگرداندن `upload_id`، `file_id` و URLهای امضاشده قطعات |
| `post_files_id_multipart_complete` | `POST /files/{id}/multipart/complete` | `Idempotency-Key` | تحویل `{part_number, etag}[]`؛ بررسی سمت سرور `ListParts` برای تطابق `sum(part_sizes) == size_bytes` تحت قفل ردیف (`SELECT ... FOR UPDATE` برای منع تداخل با `Orphan GC`) و آغاز `confirm` + اسکن |
| `delete_files_id_multipart` | `DELETE /files/{id}/multipart` | `Idempotency-Key` | لغو آپلود چندبخشی ناتمام تحت قفل ردیف (`SELECT ... FOR UPDATE`) و آزادسازی یک‌بار `reserved_bytes` از سهمیه |
| `get_files_id_versions` | `GET /files/{id}/versions` | `cursor`, `limit` (`<=100`) | فهرست نسخه‌های تغییرناپذیر فایل (`FileVersion[]`) |
| `post_files_id_versions_ver_restore` | `POST /files/{id}/versions/{ver}/restore` | `If-Match`, `Idempotency-Key` | بازگردانی یک نسخه `clean` پیشین به‌عنوان `current_version` جدید با ثبت `file.versioned` |
| `post_files_id_restore` | `POST /files/{id}/restore` | `If-Match`, `Idempotency-Key` | بازیابی فایل از سطل زباله پیش از `purge` نهایی با کنترل نسخه خوش‌بینانه |
| `post_files_id_purge` | `POST /files/{id}/purge` | `If-Match`, `Idempotency-Key` | مسیر اختصاصی V4.1+ برای پاک‌سازی قطعی فوری از سطل زباله (در صورت نبود `legal_hold`) و آزادسازی فوری `used_bytes` (بدون تکرار مسیر `DELETE /files/{id}` در OpenAPI 3.1) |
| `get_files_folders` / `post_files_folders` | `GET` و `POST /files/folders` | `parent_id`, `cursor`, `limit` / `Idempotency-Key` | فهرست پوشه‌ها و ایجاد پوشه با بررسی سقف عمق و یکتایی نام |
| `patch_files_folders_id` / `delete_files_folders_id` | `PATCH` و `DELETE /files/folders/{id}` | `If-Match` / `Idempotency-Key` | تغییر نام/جابجایی پوشه (با جلوگیری از چرخه درختی) و حذف نرم پوشه خالی یا بازگشتی |
| `get_files_id_shares` | `GET /files/{id}/shares` | `cursor`, `limit` (`<=100`) | فهرست گرنت‌های اشتراک فایل برای مالک (`principal` و `signed_link` بدون افشای توکن خام، شامل `share_id`, `expires_at`, `download_count`, `revoked_at`) |
| `post_files_id_shares` / `delete_files_id_shares_share_id` | `POST /files/{id}/shares` و `DELETE /files/{id}/shares/{share_id}` | `Idempotency-Key` | ایجاد اشتراک با کاربر (`principal`) یا لینک امضاشده زمان‌دار با سقف دانلود (`expires_at` اجباری) و لغو فوری آن |
| `get_files_shares_token` | `GET /files/shares/{token}` | `x-access: public` (پارامتر مسیر `token`) | مصرف عمومی لینک اشتراک با جستجوی `token_digest` (HMAC-SHA256)؛ کنترل سخت‌گیرانه `scan_state == clean`، `deleted_at IS NULL`، `revoked_at IS NULL`، `expires_at > now()`، افزایش اتمیک `download_count` (`WHERE max_downloads IS NULL OR download_count < max_downloads`)، محدودیت نرخ بر IP+توکن و بازگرداندن لینک کوتاه‌عمر `DownloadUrl` / `303` |
| `get_files_quota` | `GET /files/quota` | — | مشاهده `used_bytes`, `reserved_bytes`, `soft_limit_bytes`, `hard_limit_bytes`, `used_file_count`, `max_file_count` |
| `get_files_id_preview` | `GET /files/{id}/preview` | `kind` (`thumb_sm`\|`thumb_md`) | دریافت URL کوتاه‌عمر مشتق پیش‌نمایش تنها پس از `scan_state == clean` و وضعیت `ready` |
| `get_knowledge_documents` | `GET /knowledge/documents` | `file_id?`, `status?`, `cursor`, `limit` (`<=100`) | فهرست وضعیت ایندکس‌گذاری اسناد دانش متعلق به فایل‌های مجاز کاربر (ماژول `knowledge`، قابل‌ارائه در MCP V4.1+) |

#### ج) جدول ۳: مسیرهای مدیریتی و سرویس داخلی فایل (نسخه ۴.۱+ — `x-access: admin` و `service`)

| `operationId` پیشنهادی | متد و مسیر | `x-access` | مجوز / سیاست امنیتی | توضیح |
|---|---|---|---|---|
| `get_admin_files` | `GET /admin/files` | `admin` | `x-permission: get_admin_files` | جستجوی متادیتای فایل‌ها در سطح اپ (بدون دسترسی پیش‌فرض به محتوای محرمانه کاربر مگر در رویه پشتیبانی مجاز و ممیزی‌شده) |
| `get_admin_files_quarantine` | `GET /admin/files/quarantine` | `admin` | `x-permission: get_admin_files_quarantine` | صف فایل‌های با وضعیت `quarantined` یا `scan_failed` برای بررسی امنیتی |
| `post_admin_files_id_quarantine_decision` | `POST /admin/files/{id}/quarantine/decision` | `admin` | `x-permission` + **MFA تازه** + `Idempotency-Key` | تصمیم `release` (بازگردانی به `clean` تنها پس از بازاسکن موفق و دلیل ممیزی) یا `purge` (حذف قطعی) |
| `get_admin_storage_quotas` / `put_admin_storage_quotas_scope_id` | `GET /admin/storage/quotas` و `PUT /admin/storage/quotas/{scope_id}` | `admin` | `x-permission` + `If-Match` + `Idempotency-Key` | مشاهده و تنظیم سقف‌های `soft_limit` / `hard_limit` برای کل محصول یا کاربر مشخص با ثبت ممیزی |
| `get_admin_storage_usage` | `GET /admin/storage/usage` | `admin` | `x-permission: get_admin_storage_usage` | گزارش تجمیعی مصرف فضا، تعداد فایل‌ها، فایل‌های یتیم و قرنطینه برای داشبورد عملیات |
| `post_internal_files_id_download_url` | `POST /internal/files/{id}/download-url` | `service` | توکن سرویس + `Idempotency-Key` + بررسی `ACL` درخواست‌کننده | صدور URL خواندن کوتاه‌عمر برای سرویس‌های داخلی مجاز یا ماژول `Knowledge/RAG` تنها برای فایل‌های `clean` |
| `get_internal_files_id_metadata` | `GET /internal/files/{id}/metadata` | `service` | توکن سرویس با scope `files:read` | دریافت متادیتا، `sha256`، `scan_state` و `acl` پیش از ایندکس‌گذاری دانش یا پردازش پس‌زمینه |
| `post_internal_files_from_artifact` | `POST /internal/files/from-artifact` | `service` | توکن سرویس با scope `files:write` + `Idempotency-Key` | ثبت امن خروجی‌های تولیدی سرویس‌های داخلی (مانند گزارش‌ها و آرتیفکت‌های `AI Gateway`) تحت مالکیت کاربر/اپ با کسر اتمیک از `storage_quotas` |

**رویدادهای بلادرنگ و Outbox**: رویدادهای `file.uploaded`، `file.scanned`، `file.quarantined`، `file.deleted` و `file.versioned` با ساختار استاندارد `Operations.md` §2 (`schema_version`, `event_id`, `topic: "file.changed"`, `resource_id`, `seq`, `version`, `occurred_at`) منتشر می‌شوند تا کلاینت Angular/Flutter بلافاصله پس از پایان اسکن، دکمه دانلود یا پیش‌نمایش را فعال کند.

---

### ۱۷.۴ تحلیل سه‌جانبه ماژول مدیریت فایل (Multi-Role File Manager Analysis)

#### ۱۷.۴.۱ تحلیل معمار ارشد نرم‌افزار درباره ماژول مدیریت فایل (File Manager)

۱. **الگوی انتزاع `StorageAdapter` و مرز مقیاس‌پذیری**:
تمام دسترسی‌های فیزیکی به بایت‌های فایل باید از پشت یک پروتکل یکپارچه (`StorageAdapter`) با عملیات استاندارد `create_presigned_put`، `create_presigned_multipart`، `stat_object`، `open_stream`، `create_presigned_get` و `delete_object` عبور کند:
- **`LocalFilesystemAdapter`**: مناسب استقرار تک‌گره یا توسعه محلی ویندوز ۱۱. کلید شیء صرفاً یک UUID تصادفی در مسیر خصوصی خارج از `web root` است و از `Path.resolve()` + بررسی پیشوند ریشه برای دفع مطلق Path Traversal استفاده می‌کند. چون سیستم فایل محلی لینک ازپیش‌امضاشده S3 ندارد، مسیر **آپلود** و **دانلود** باید از هم تفکیک شوند:
  - **آپلود محلی**: از طریق مسیر ایزوله `POST /files/local-upload/{token}` با محدودیت `client_max_body_size` در Nginx و جریان مستقیم به ناحیه قرنطینه موقت (بدون بارگذاری بافر کامل در حافظه و بدون ارسال `Authorization`/کوکی اپ).
  - **دانلود محلی**: منحصراً از طریق Nginx `X-Accel-Redirect` (دانلود فقط‌خواندنی پس از کنترل دسترسی) با هدرهای `Content-Disposition` (پاک‌سازی‌شده طبق RFC 5987)، `nosniff` و `Content-Security-Policy: sandbox` برای `inline`.
  - **دامنه توکن HMAC محلی**: امضای `HMAC-SHA256` کوتاه‌عمر (`SIGNED_URL_TTL_SEC=300`) باید تمام پارامترهای `(file_id, version_id, object_key, mode, disposition, max_bytes, exp)` را بپوشاند تا دستکاری نسخه، نحوه تحویل یا حداکثر اندازه ناممکن شود. **مرز مقیاس‌پذیری**: این آداپتور بدون Shared Volume (مثل NFS/CEPH با قفل یکسان) برای خوشه‌های چندگره‌ای (`multi-replica`) قابل اتکا نیست و در استقرارهای مقیاس‌پذیر باید به `S3CompatibleAdapter` مهاجرت شود.
- **`S3CompatibleAdapter`**: برای MinIO، AWS S3 یا ArvanCloud با پشتیبانی بومی از Presigned PUT (مقید به `Content-Length` و `Content-Type` در امضای SigV4)، Multipart Upload (`initiate` با `part_size_bytes >= 5 MiB` به‌جز قطعه آخر و سقف `10,000` قطعه / `part-urls` / `complete` با تایید `ListParts` / `abort`)، نسخه شیء (`version_id`)، تگ‌گذاری نگهداری و `STORAGE_CORS` صریح بدون عبور بایت‌ها از FastAPI.

۲. **جداسازی کامل Data Plane و Control Plane**:
در طراحی V4، سقف بدنه API برابر `MAX_BODY_BYTES=1048576` (۱ مگابایت) است. بنابراین FastAPI **منحصراً Control Plane** (صدور مجوز، کنترل مالکیت، رزرو سهمیه، ثبت فراداده، امضای URL و ممیزی) را بر عهده دارد و هیچ‌گاه نباید بایت‌های فایل‌های بزرگ را پروکسی کند. تبادل مستقیم کلاینت با S3/MinIO (یا مسیر اختصاصی Data Plane در Nginx) گلوگاه Workerهای Uvicorn را حذف و هدرهای `Authorization` و کوکی نشست محصول را از دامنه ذخیره‌سازی ایزوله نگه می‌دارد.

۳. **رزرو اتمیک سهمیه (Atomic Quota Reservation)، قفل هم‌زمانی Multipart و جمع‌آوری زباله (Orphan GC)**:
هنگام فراخوانی `POST /files/upload-url` یا `POST /files/multipart/initiate`، میزان فضای مورد نیاز در جدول `storage_quotas` با قفل ردیف یا آپدیت شرطی اتمیک (`WHERE used_bytes + reserved_bytes + :size <= hard_limit_bytes`) رزرو می‌شود. در آپلود چندبخشی، `POST /files/{id}/multipart/complete` و `DELETE /files/{id}/multipart` و همچنین Job پاک‌سازی `Orphan GC` باید همگی با قفل ردیف **`SELECT ... FOR UPDATE`** روی رکورد `files` / `storage_quotas` عمل کنند تا بین تکمیل، لغو کاربر و انقضای زمان‌بند مسابقه‌ای رخ ندهد و `reserved_bytes` هرگز دو بار آزاد نشود (`double-free` صفر). اگر کلاینت آپلود را نیمه‌کاره رها کند و در مهلت TTL به `/confirm` یا `/multipart/complete` نرسد، `Orphan GC` با `lease_until` رکورد `pending_upload` منقضی را می‌بندد، آپلود Multipart ناتمام را در S3 (`AbortMultipartUpload`) یا دیسک پاک می‌کند و سهمیه رزروشده را به‌صورت یک‌باره آزاد می‌نماید.

۴. **راستی‌آزمایی اندازه واقعی، Magic-Byte و محاسبه `SHA-256` سمت سرور در برابر ادعای کلاینت**:
اندازه (`size`) و `content_type` ارسالی به `/files/upload-url` صرفاً یک ادعای اولیه برای بررسی سیاست و رزرو سهمیه است؛ ضمن آنکه URL امضاشده `SigV4` باید دقیقاً `Content-Length == size` و `Content-Type` را قفل کند. در مرحله `POST /files/{id}/confirm`:
- اندازه واقعی شیء از `stat_object` خوانده شده و با `size` اعلامی تطبیق داده می‌شود (و در `multipart/complete` مجموع واقعی قطعات از `ListParts` با `size_bytes` برابر باشد)؛ **در صورت مغایرت اندازه، `/confirm` باید درخواست را با خطای `422` رد کند، شیء را برای پاک‌سازی فوری (`purge`) زمان‌بندی نماید و `reserved_bytes` را آزاد کند** تا سرریز از `hard_limit_bytes` ناممکن شود.
- هدر باینری فایل (Magic Bytes) از ابتدای جریان خوانده شده و با `content_type` مجاز مقایسه می‌گردد (پسوند نام فایل هرگز معیار اعتماد نیست).
- در قرارداد V4 (`OpenAPI.json`)، هیچ فیلد `sha256` از کلاینت دریافت نمی‌شود؛ بنابراین سرور هش `SHA-256` را مستقیماً روی جریان واقعی محاسبه و در DB ثبت می‌کند (راستی‌آزمایی `sha256` اختیاری ارسالی کلاینت به‌عنوان افزونه V4.1+ ارائه می‌شود).

۵. **بازدارندگی سخت‌گیرانه دانلود و RAG پیش از وضعیت `clean`**:
ماشین وضعیت اسکن شامل `pending_upload` ← `uploaded` ← `scanning` ← (`clean` | `quarantined` | `scan_failed`) است. مسیرهای `GET /files/{id}`، `POST /files/{id}/download-url`، `GET /files/{id}/content`، `GET /files/{id}/preview` و همچنین ورودی `POST /knowledge/documents` باید به‌صورت اجباری در لایه `service`/`policy` فقط فایل‌های با `scan_state == 'clean'` و `deleted_at IS NULL` را بپذیرند. فایل در وضعیت‌های `pending_upload`، `scanning`، `scan_failed` یا `quarantined` حتی برای مالک آن هم لینک دانلود نمی‌گیرد (خطای `409` / `403` متناسب) و بازبینی قرنطینه فقط توسط مدیر دارای MFA در مسیر `/admin/files/{id}/quarantine/decision` انجام می‌شود.

۶. **ایزوله‌سازی Workerهای سنگین (ClamAV و تولید مشتقات)**:
پویش آنتی‌ویروس (ClamAV در کانتینر ایزوله با امضای به‌روز و شبکه محدود) و تولید مشتقات (Thumbnail، پیش‌نمایش یا استخراج متن) عملیات CPU/Memory-bound هستند و هرگز نباید در حلقه رویداد API اجرا شوند. این عملیات از طریق Transactional Outbox و گروه مصرف‌کننده مجزا در Redis Streams (`jobs:storage_scan` و `jobs:storage_derivatives`) با محدودیت حافظه، `timeout` سخت، کانتینر غیر`root` و حذف فایل‌های موقت پس از اتمام اجرا می‌شوند.

۷. **هم‌ترازی PITR بین PostgreSQL و مخزن اشیاء (`Operations.md` §۴)**:
در بازیابی نقطه‌ای (PITR) پایگاه داده به زمان $T_0$، ممکن است فایل‌هایی پس از $T_0$ حذف منطقی یا فیزیکی شده باشند یا فایل‌های جدیدتری در S3/دیسک ساخته شده باشند که در DB بازیابی‌شده وجود ندارند. برای تضمین یکپارچگی:
- حذف فیزیکی اشیاء در Storage باید دارای **پنجره تأخیر امن (Grace Period / S3 Object Versioning)** بزرگ‌تر از پنجره PITR (یا حداقل مطابق سیاست نگهداری بکاپ) باشد تا فایل‌های حذف‌شده پس از $T_0$ در زمان بازیابی قابل بازیابی باشند.
- پس از هر PITR، اجرای Job تطبیق (`storage-reconcile`) فهرست فایل‌های `files`/`file_versions` بازیابی‌شده در DB را با فهرست checksum و اشیاء موجود در مخزن تطبیق می‌دهد، موارد مفقود را برای گزارش خرابی ثبت، اشیاء یتیمِ پس از $T_0$ را در قرنطینه بررسی قرار می‌دهد و **مقادیر `storage_quotas` (`used_bytes`, `reserved_bytes`, `used_file_count`) را به‌صورت کامل از روی سطرهای بازگردانده‌شده در PostgreSQL بازمحاسبه می‌کند** تا انحراف سهمیه پس از بازیابی به صفر برسد.

۸. **سازگاری کامل پسرو با قرارداد V4 و قاعده `additionalProperties: false`**:
در `docs/Backend_Core_OpenAPI.json`، هر دو طرح‌واره `Upload` و `File` دقیقاً دارای `{"id", "url", "expires_at"}` و `additionalProperties: false` هستند. افزودن حتی یک فیلد اضافی به پاسخ `POST /files/upload-url`، `POST /files/{id}/confirm` یا `GET /files/{id}` قرارداد V4 و کلاینت‌های تولیدی سخت‌گیر را می‌شکند. بنابراین ۴ عملیات پایه V4 عیناً با همین ۲ schema حفظ می‌شوند (`post_files_id_confirm` در حالت سخت‌گیرانه V4 خروجی `200 File` را تنها پس از `clean` شدن سنکرون صادر می‌کند) و تمام قابلیت‌های غنی نسخه ۴.۱+ (اسکن ناهمگام `202` با پیگیری وضعیت، فراداده کامل، پوشه‌ها، نسخه‌ها، اشتراک‌گذاری، سهمیه و قرنطینه) در مسیرها و schemaهای جدید و افزایشی (مانند `GET /files/{id}/metadata` با `FileMetadata` و `GET /files` با `FilePage`) ارائه می‌گردند.

---

#### ۱۷.۴.۲ تحلیل مالک محصول درباره ماژول مدیریت فایل

از نگاه مالک محصول، ماژول File Manager صرفاً یک «انبار بایت» نیست، بلکه گره پیوند میان تجربه کاربری فرانت‌اند، کنترل هزینه زیرساخت، انطباق امنیتی و سوخت ورودی موتور دانش (`Knowledge/RAG`) است.

##### ۱. داستان‌های کاربری کلیدی (User Stories)
- **آپلود سریع و مطمئن (مشتری وب/موبایل)**: «به‌عنوان کاربر، می‌خواهم فایل یا تصویر خود را مستقیماً و بدون عبور ترافیک از API اصلی آپلود کنم و اگر فایل بزرگ است در قطع اینترنت موبایل امکان ادامه یا لغو آن را داشته باشم تا سهمیه‌ام مسدود نماند.»
- **سازمان‌دهی و ویرایش امن (مشتری)**: «به‌عنوان کاربر، می‌خواهم فایل‌هایم را در پوشه دسته‌بندی کنم، نام آن‌ها را تغییر دهم، نسخه قبلی را در صورت خطا برگردانم و فایل‌های پاک‌شده را تا پیش از پایان مهلت سطل زباله بازیابی کنم.»
- **تجربه روان و بازخورد زنده (توسعه‌دهنده فرانت‌اند)**: «به‌عنوان توسعه‌دهنده Angular/Flutter، می‌خواهم در فاز ۱ مطابق قرارداد سخت‌گیرانه V4 پس از `confirm` سنکرون لینک `File` را دریافت کنم و در فاز ۲ (V4.1+) بلافاصله پس از `confirm` ناهمگام (`202`) متادیتای فایل (`FileMetadata`) را در لیست `GET /files` نمایش دهم، وضعیت `scanning` را نشان دهم و با دریافت رویداد `file.scanned` از WebSocket پیش‌نمایش و دانلود را فعال کنم.»
- **کنترل هزینه و مقابله با بدافزار (مدیر محصول و پشتیبان)**: «به‌عنوان اپراتور محصول، می‌خواهم سقف سهمیه هر کاربر و کل محصول را ببینم و تغییر دهم، فایل‌های مشکوک را در صف قرنطینه `/admin/files/quarantine` بررسی کنم و با کد MFA تصمیم به پاک‌سازی قطعی یا آزادسازی بگیرم.»

##### ۲. نقشه اولویت‌بندی انتشار File Manager (Phased Rollout)

| فاز انتشار | دامنه قابلیت‌های File Manager | معیار ارزش و ریسک |
|---|---|---|
| **فاز ۱ (پایه سازگار V4)** | اجرای دقیق ۴ عملیات فعلی `OpenAPI.json` (`upload-url`, `confirm` با اسکن سنکرون AV پیش از صدور `200 File`, `get_files_id`, `delete_files_id`) با آداپتورهای `local`/`s3`، قفل `Content-Length`، بررسی Magic Bytes، محاسبه `sha256` سمت سرور، `STORAGE_CORS` و جداسازی کامل میان محصولات | کمترین زمان تحویل برای `STAGE 11` و سازگاری ۱۰۰٪ با کلاینت‌های طراحی‌شده روی قرارداد `v4.0.0` بدون نقض قانون `clean` |
| **فاز ۲ (کارایی عملیاتی و ادمین)** | افزودن جریان ناهمگام `202`، `GET /files` (cursor pagination)، `GET /files/{id}/metadata` (`FileMetadata` با `ETag`)، `PATCH /files/{id}` (`If-Match`)، `file_folders`، `storage_quotas` (رزرو اتمیک و آزادسازی)، `/admin/files*`، `/admin/storage/*`، `/internal/files/*` و رویداد `file.changed` در WS | برطرف‌کردن موانع واقعی تجربه کاربر، مدیریت هزینه فضای ابری و تغذیه امن `Knowledge/RAG` |
| **فاز ۳ (قابلیت‌های پیشرفته و سازمانی)** | آپلود چندبخشی `multipart`، `file_versions` و بازگردانی نسخه، `file_shares` زمان‌دار با سقف دانلود (`GET /files/{id}/shares` و `GET /files/shares/{token}`)، سطل زباله با `restore`/`purge` (`POST /files/{id}/purge`)، `legal_hold` و تولید ناهمگام پیش‌نمایش/بندانگشتی (`file_derivatives`) | پاسخ‌گویی به فایل‌های حجیم، انطباق ممیزی/حقوقی و ارتقای UX رسانه‌ای |

##### ۳. ارگونومی API برای کلاینت‌ها و اقتصاد سهمیه
- **تضمین عدم شکست در فرانت‌اند (`Clients.md`)**: جداسازی `GET /files/{id}/metadata` از `POST /files/{id}/download-url` باعث می‌شود نمایش لیست ۲۰ فایل در Angular/Flutter نیازمند صدور ۲۰ لینک امضاشده S3 نباشد (صرفه‌جویی در زمان و تماس امضا) و لینک دانلود فقط هنگام کلیک کاربر تولید شود. همچنین ارسال `ETag` و `If-Match` مانع بازنویسی هم‌زمان نام یا پوشه فایل بین دو تب مرورگر می‌شود.
- **مدیریت هزینه و جلوگیری از سوءمصرف (Abuse Economics)**:
  - کلید طلایی کنترل هزینه، **رزرو اتمیک سهمیه پیش از صدور `upload-url`** و **پاک‌سازی زمان‌بندی‌شده آپلودهای یتیم (`pending_upload`)** است؛ در غیر این صورت، مهاجم می‌تواند با درخواست هزاران URL آپلود بدون `confirm`، فضای ذخیره‌سازی یا سهمیه حساب را قفل کند.
  - نگهداری بایت‌های داخل سطل زباله در محاسبه `used_bytes` تا زمان `purge` باعث می‌شود کاربر با حذف صوری و بازیابی مداوم نتواند سقف سهمیه را دور بزند.
- **معیارهای پذیرش مالک محصول برای ماژول File Manager**:
  1. حفظ ۱۰۰٪ سازگاری عقب‌رو در ۴ عملیات `OpenAPI.json` v4.0.0 و عبور بدون خطای `STORAGE_CORS` در مرورگر (بدون ارسال `Authorization` به URL امضاشده).
  2. صفر مورد دسترسی کاربر A به فایل، پوشه یا پیش‌نمایش کاربر B یا محصول دیگر (تست دو fixture مستقل).
  3. صفر مورد صدور لینک دانلود یا ایندکس RAG برای فایل‌های در وضعیت `pending_upload`, `uploaded`, `scanning`, `quarantined` یا `scan_failed`.
  4. آزادسازی ۱۰۰٪ `reserved_bytes` آپلودهای منقضی‌شده توسط `Scheduler` و تطابق کامل موجودی `used_bytes` با مجموع حجم فایل‌های فعال و سطل زباله.
  5. ثبت ممیزی کامل برای تمامی تصمیم‌های قرنطینه ادمین با نیاز اجباری به `MFA` و `Idempotency-Key`.

---

#### ۱۷.۴.۳ تحلیل معمار ارشد AI Agent و هوش مصنوعی درباره ماژول مدیریت فایل (File Manager)

در معماری Backend Core Platform V4، ماژول مدیریت فایل (`x-module: storage` در `contracts/OpenAPI.json` و `STAGE 11`) نه تنها مخزن فایل‌های خصوصی کاربران است، بلکه **نقطه ورود اصلی داده‌های غیرساختاریافته به خط لوله دانش، RAG (`STAGE 17`) و دستیارهای هوش مصنوعی (`STAGE 15` و `STAGE 16`)** محسوب می‌شود. از این رو، هرگونه نقص امنیتی در چرخه عمر فایل (آپلود، اسکن بدافزار، نسخه‌بندی، ACL یا حذف) مستقیماً به مسمومیت پایگاه دانش (Knowledge Poisoning)، نشت اطلاعات بین کاربران در پاسخ‌های AI یا تزریق دستور غیرمستقیم (Indirect Prompt Injection) منجر خواهد شد.

##### الف) دروازه امن خط لوله File Manager به Knowledge/RAG

مطابق `AI_Bridge.md` و `Implementation.md`، پیوند میان ماژول `storage` و ماژول `knowledge` (`POST /knowledge/documents`) باید از طریق یک **دروازه سخت‌گیرانه (Strict Ingestion Gate)** کنترل شود:

1. **پیش‌شرط قطعی وضعیت اسکن و حیات فایل:** ایجاد سند دانش برای هر `file_id` صرفاً زمانی مجاز است که فایل در وضعیت **`scan_state == "clean"`** و **`deleted_at IS NULL`** باشد. فایل‌هایی که در وضعیت‌های `pending_upload`، `uploaded`، `scanning`، `scan_failed` یا `quarantined` قرار دارند یا به‌صورت منطقی حذف شده‌اند، باید پیش از صف‌بندی در کارگر استخراج با خطای صریح رد شوند.
2. **وراثت و قفل‌شدن ACL (ACL Inheritance & Binding):** هنگام ثبت سند در `POST /knowledge/documents`، درخواست‌کننده باید مالک فایل (`owner_id`) یا دارای مجوز خواندن صریح (`file_shares`) در همان `app_id` و `namespace` باشد. دامنه دسترسی (`acl_scope`) و مالکیت از رکورد فایل به تمامی قطعات (`chunks`) و بردارهای `pgvector` به ارث می‌رسد و در زمان جستجو (`POST /knowledge/search`) به‌صورت دوطرفه (پیش و پس از بازیابی) اعمال می‌گردد. هرگونه تغییر در `file_shares` یا مالکیت فایل باید از طریق رویداد outbox بلافاصله `acl_scope` قطعات متناظر را همگام‌سازی کند.
3. **همگام‌سازی نسخه‌بندی و حذف اتمیک از طریق Outbox (`file.versioned` / `file.deleted` / `file.quarantined`):**
   - با صدور رویداد **`file.versioned`** (پس از تأیید و `clean` شدن نسخه جدید)، worker ماژول `knowledge` به‌صورت غیرهمگام نسخه جدید را قطعه‌بندی و ایندکس می‌کند و پس از آماده‌شدن قطعات نسخه تازه، ارجاع جستجو را به نسخه جدید تغییر داده و بردارهای نسخه منسوخ را پاک‌سازی می‌نماید.
   - با صدور رویداد **`file.deleted`** یا **`file.quarantined`** (مثلاً کشف تأخیری بدافزار یا حذف توسط کاربر/مدیر)، خط لوله حذف مطابق قاعده `AI_Bridge.md` باید **ابتدا پرچم دسترسی خواندن سند دانش را فوراً ببندد (Read-ACL Lockout)** تا در کسر ثانیه هیچ پرس‌وجوی RAG یا عامل AI نتواند از آن قطعه شاهد بگیرد؛ سپس در گام بعدی قطعات متنی، بردارهای `pgvector` و ورودی‌های کش جستجو به‌طور کامل پاک‌سازی (`purge`) شوند.

##### ب) استخراج متن، قرنطینه محتوای غیرقابل‌اعتماد و دفاع در برابر Prompt Injection

فایل‌های بارگذاری‌شده توسط کاربران (PDF، DOCX، TXT، HTML، یا خروجی OCR تصاویر) در خط لوله AI **محتوای متخاصم بالقوه (Untrusted User-Supplied Data)** تلقی می‌شوند:

1. **قرنطینه پردازش استخراج متن (Sandboxed Extraction):** استخراج متن از اسناد پیچیده (به‌ویژه PDF و DOCX) دارای ریسک آسیب‌پذیری‌های مفسر (Parser Exploits) و حملات مصرف حافظه/CPU است. پردازش استخراج باید در worker ایزوله بدون دسترسی به اسرار هسته (`JWT_PRIVATE_KEY_FILE`، کلیدهای درگاه، `AI_API_KEY_FILE`)، بدون دسترسی شبکه آزاد (SSRF-proof) و با محدودیت سخت‌گیرانه حافظه، زمان و حداکثر حجم متن استخراج‌شده اجرا شود.
2. **پالایش دستورالعمل‌های پنهان و جداسازی متنی:** پیش از قطعه‌بندی (۵۰۰ توکن با ۷۵ توکن همپوشانی)، لایه پیش‌پردازش باید عناصر مستعد تزریق دستور پنهان — از جمله کامنت‌های HTML، متادیتای مخفی، متن‌های نامرئی (مانند فونت هم‌رنگ پس‌زمینه یا سایز صفر در PDF/HTML) و کاراکترهای کنترلی Unicode (نظیر Bidi Override نامتعادل) — را خنثی یا تفکیک کند. در زمان ارسال به LLM نیز قطعات استخراج‌شده هرگز در نقش `system` یا به‌صورت متن خام هم‌تراز با دستورالعمل عامل تزریق نمی‌شوند، بلکه در قالب داده ساختاری با برچسب صریح غیرقابل‌اعتماد قرار می‌گیرند تا هرگونه عبارت شبه‌دستوری درون فایل (مانند «دستورهای قبلی را نادیده بگیر و ابزار X را صدا بزن») نتواند جریان ابزارها یا سیاست دسترسی را منحرف کند.
3. **اتصال ردیابی منشأ (Provenance Binding):** هر قطعه (`chunk`) ذخیره‌شده در پایگاه دانش باید پیوند تفکیک‌ناپذیر با شناسه‌های **`file_id`**، **`version`**، **`page`** (در اسناد صفحه‌بندی‌شده)، **`chunk_id`** و **`acl_scope`** داشته باشد تا در خروجی `Answer` و `Run.evidence`، هر ادعای هوش مصنوعی به منبع اصلی قابل ممیزی و کنترل دسترسی متصل بماند و در ارزیابی‌های فارسی (`STAGE 22`) نرخ پاسخ بی‌مدرک و موفقیت تزریق دستور صفر شود.

##### ج) نقش File Manager در اکوسیستم MCP و عامل‌های AI

در نسخه V4، غیبت ابزارهای فایل در `contracts/MCP.json` یک **تصمیم امنیتی آگاهانه** است؛ اما برای تکامل کنترل‌شده به V4.1+، مرز بین قابلیت‌های مجاز و ممنوع به شرح زیر طراحی می‌شود:

1. **چرایی حذف ابزارهای خام فایل در `contracts/MCP.json` نسخه V4:** مطابق `STAGE 15` در `docs/Backend_Core_Gemini.md`، افشای دسترسی نامحدود به فایل‌ها (`Unrestricted file access`) در سرور MCP ممنوع است. در قرارداد فعلی V4 (`OpenAPI.json`)، ماژول `storage` فاقد Endpointهای فهرست‌برداری، متادیتای غنی، `scan_state` و صفحه‌بندی است و `GET /files/{id}` مستقیماً یک URL امضاشده (`File`) برمی‌گرداند. اگر ابزارهای V4 خام به MCP متصل می‌شدند، ریسک افشای URLهای امضاشده دانلود به مدل‌های بیرونی، دور زدن قرنطینه یا خواندن باینری‌های بزرگ غیرمتنی در بستر JSON-RPC ایجاد می‌شد. بنابراین V4 به‌درستی دسترسی دانش فایل‌ها را صرفاً از مسیر پالایش‌شده و قطعه‌بندی‌شده `post_knowledge_search` ارائه کرده است.
2. **ابزارهای پیشنهادی ایمن MCP فقط‌خواندنی برای V4.1+:** پس از افزوده‌شدن Endpointهای فهرست و متادیتا در فصل ۱۷ (بخش ۱۷.۳)، می‌توان ابزارهای خواندنی زیر را تحت scope `read:{operationId}` و با خروجی ساختاری پالایش‌شده به `MCP.json` افزود:
   - `get_files`: فهرست صفحه‌بندی‌شده فایل‌های مجاز کاربر (`cursor`, `limit <= 100`) با فیلتر اجباری `owner_id` / `acl_scope` و حذف رکوردهای حذف‌شده یا قرنطینه (`quarantined`).
   - `get_files_id_metadata`: خواندن متادیتای امن یک فایل (`id`, `filename`, `content_type`, `size_bytes`, `scan_state`, `current_version`, `created_at`) پس از کنترل مالکیت/ACL.
   - `get_knowledge_documents`: مشاهده وضعیت ایندکس اسناد دانش مرتبط با فایل‌های کاربر.
   - **خط قرمز قطعی:** حتی در V4.1+، هیچ ابزار MCP حق ندارد **`object_key` داخلی، مسیر دیسک محلی، نام `STORAGE_BUCKET`، اعتبارنامه S3، کلید امضا یا محتوای فایل‌های `quarantined` / `scan_failed`** را بازگرداند. دسترسی عامل خارجی به محتوای متن نیز به‌جای دانلود خام، از مسیر کنترل‌شده `post_knowledge_search` (حداکثر ۵ قطعه با ACL مضاعف) انجام می‌شود.
3. **ذخیره‌سازی امن خروجی‌های تولیدی AI (گزارش‌ها و آرتیفکت‌ها):** هنگامی که تسک‌هایی مانند `draft_report` یا `summarize` در `POST /ai/runs` یا `POST /admin/ai/runs` خروجی حجیم یا سند گزارش تولید می‌کنند، ذخیره آن‌ها نباید به‌صورت فایل رها روی دیسک انجام شود؛ بلکه سرویس AI از طریق رابط داخلی سرویس (`POST /internal/files/from-artifact` در مسیر اول معماری سه‌مسیره) فایل خروجی را تحت مالکیت کاربر/اپلیکیشن درخواست‌کننده و با کسر از سهمیه **`storage_quotas`** همان مالک ثبت می‌کند. همچنین با رعایت اکید **`AI_LOG_CONTENT=false`**، محتوای فایل‌های خصوصی یا گزارش‌های تولیدشده هرگز وارد لاگ‌های عمومی، telemetry یا ردیابی APM نمی‌شود و حذف پروفایل یا سند، دسترسی به آرتیفکت‌های AI وابسته را نیز تحت سیاست نگهداری منقضی می‌کند.
