# Backend Core Platform — Master Roadmap

> **Scope:** Complete phased roadmap synthesizing V4.0 (`Backend_Core_OpenAPI.json` 85 ops / 43 schemas, `MCP.json` 10 tools, `Gemini.md` `STAGE 00`–`STAGE 24`, `Codex.md` 6 phases), V4.1 (Ch. 17 File Manager + 6 Review Fixes + V5 high-ROI tooling), V5.0, and V5.1.  
> **Architecture Reference:** [BackendPlatform_Architectural_Analysis.md](BackendPlatform_Architectural_Analysis.md)  
> **Status Tracking:** Checkboxes `- [ ]` updated atomically (`Tick-as-you-go`) as each task clears all 4 Swiss-Cheese layers.

---

## 1. Release Grouping & Wave Overview

| Release | Waves | Scope Summary | Tasks |
|---|---|---|---:|
| **Release 1 — `V4.0 + V4.1`** *(Approved Scope — Now)* | Waves 1–6 | Complete V4.0 core (85/85 ops, 43 schemas, 10 MCP tools, `STAGE 00`–`24`) + V4.1 File Manager (`T-3.3a`/`b`/`c`: 6 tables, additive endpoints) + all 6 Review Fixes (`D-13`, `D-14`, `size>=1`, `NULLS NOT DISTINCT`, version quota, cursor pagination) + V5 high-ROI tooling (`PgBouncer`, `CLI doctor`, `SDK generator`, contract testing) | 23 *(incl. `T-3.3a/b/c` + 2 wiring checkpoints)* |
| **Release 2 — `V5.0`** *(Deferred)* | Wave 7 | `Webhook Engine` (on outbox), `Intra-App Multi-Tenancy (RLS)`, `Plugin SDK`, `API Versioning`, `PII Redaction + AI Guardrails + Prompt Registry`, `API Key Management + Kill Switch + Field-Level Encryption + Immutable Audit Chain` | 5 *(incl. split `T-7.3a`/`T-7.3b` + 1 wiring checkpoint)* |
| **Release 3 — `V5.1`** *(Deferred)* | Wave 8 | `Lightweight Workflow Engine` (PG + Redis Streams), `Read-Only Control Plane` (mTLS telemetry + pull signed policies), `AI Agent Registry + Evaluation + Strict-ACL Semantic Cache` | 4 *(incl. 1 wiring checkpoint)* |

**Total:** 8 Waves, **32 atomic tasks** (28 feature/module tasks + 4 sequential wiring checkpoints `T-3.5`, `T-5.5`, `T-7.4`, `T-8.4`). Zero overlapping `File Ownership` within any parallel batch. *(Approved HITL Decisions: Release 1 scope `Waves 1–6`; local `.venv` SQLite/mock + prod Docker templates; `T-3.3` split into `T-3.3a/b/c` with sync AV cap + additive `POST /files/{id}/confirm-async`; `payment.late_paid` & `manual_required` `>20m` NextPay refunds; branch `feat/backend-core-platform-v4` with atomic local commits.)*

---

## 2. Exact OpenAPI v4.0.0 Operation Coverage Matrix (85/85)

| `x-module` | OpenAPI Ops | Assigned Task(s) |
|---|---:|---|
| `core` | 43 | `T-1.1` (3: `get_config`, `get_health_live`, `get_health_ready`), `T-2.2` (27: user/native/admin auth, `get_me`, `get_admin_me`, sessions, OTP, password, email verify, CSRF), `T-2.3` (13: admin dashboard, users, roles, settings, audit, notifications list) |
| `billing` | 11 | `T-4.1` (all 11: providers, callback, intents, payments, status, admin payments/reconcile/refunds/decision) |
| `ai` | 10 | `T-5.3` (all 10: runs, cancel, usage, admin runs/usage/proposals/decision) |
| `bridge` | 6 | `T-5.1` (all 6: tools, invoke, admin connections list/create/accept/delete) |
| `ops` | 5 | `T-2.3` (all 5: admin ops health/metrics, jobs, flags get/put) |
| `storage` | 4 | `T-3.3a` (4 strict V4 ops), `T-3.3b` (V4.1a async `202` + metadata/folders/quotas/admin/internal), `T-3.3c` (V4.1b multipart/versions/shares/derivatives/legal hold) |
| `knowledge` | 3 | `T-5.4` (all 3: documents post/delete, search + V4.1+ `GET /knowledge/documents`) |
| `realtime` | 2 | `T-3.4` (all 2: `stream_ticket`, `admin_stream_ticket` + WSS endpoints) |
| `notifications` | 1 | `T-3.2` (1: `post_internal_notifications` + SMS.ir/SMTP/mock adapters) |
| **Total** | **85** | **100% mapped (+ 10/10 `MCP.json` tools in `T-5.2` & 13+ CLI commands in `T-6.1`)** |

---

## 3. Release 1 — `V4.0 Core + V4.1 File Manager + V5 High-ROI Tooling`

### Wave 1 — Foundation, Database, Dual Redis & Infrastructure Templates *(Codex Phase 1: `STAGE 00–04, 07`)*

- [x] **T-1.1 — Core Foundation, Typed Config, 13-Element Registry & Feature Flags**
  - **Stages:** `STAGE 00`, `STAGE 01`, `STAGE 03`
  - **Prerequisites:** None (Wave 1 entry; run sequentially before `T-1.2`..`T-1.4`)
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `pyproject.toml`, `requirements.lock`, `.gitignore`, `.dockerignore`, `platform/packages/platform_core/**`, `platform/src/core/**`, `platform/src/configuration/**`, `platform/src/registry/**`, `platform/src/feature_flags/**`, `tests/unit/test_core_foundation.py`
  - **Deliverables:**
    - Initialize `.venv` (`py -3 -m venv .venv`), install pinned core deps (`fastapi`, `pydantic`, `pydantic-settings`, `sqlalchemy[asyncio]`, `alembic`, `aiosqlite`, `httpx`, `argon2-cffi`, `pyjwt[crypto]`, `redis`, `pyotp`, `pyyaml`, `prometheus-client`, `jsonschema`) + `[tool.pyproject]` optional extras (`[pg]`: `asyncpg`, `pgvector`; `[s3]`: `aiobotocore`/`boto3`; `[ai]`: provider adapters; `[mcp]`: official `mcp` SDK; `[media]`: `pillow`, `pypdf`; `[otel]`: `opentelemetry-*`; `[dev]`: `pytest`, `pytest-asyncio`, `ruff`, `mypy`), baseline `[tool.mypy]` (`check_untyped_defs=true`, `disallow_untyped_defs=true` on `platform_core`), and lock `requirements.lock` (`SC-06`, `SC-19`, `SC-20`).
    - Repo-root layout note (`SC-17`): `pyproject.toml`, `requirements.lock`, `alembic.ini`, `.env.example`, and `tests/` sit at repo root (`project-profile.md`); pass `--env-file ../.env` when invoking `platform/compose.yaml`.
    - `platform_core`: UTC clock helpers, `Request-ID`, standardized `Error` / `FieldError` / `Ok` / pagination cursor schemas, exception handlers (zero sensitive leakage), and shared `Protocol` port base (`EncryptionProvider`, ops stats ports per `SC-07`).
    - `configuration`: 5-level precedence (`package default -> env -> app -> deploy -> *_FILE secret`), secret-conflict fail-fast, production guardrails (reject `localhost`, sample domains, weak/empty/duplicate secrets, `DEBUG=true`, mock/sandbox in prod), legacy-key mapping (`D-10`: `REDIS_URL_FILE`, `CORS_ORIGINS` deprecated -> split keys), zero-secret enforcement for disabled modules.
    - `registry`: 13-element `ModuleManifest` contract, DAG topological cycle check (`StartupError`), zero-route/zero-worker/zero-secret for disabled modules, non-destructive disablement.
    - `feature_flags`: versioned flag service (`enabled`, `version`) with non-destructive toggling.
    - `core/main.py`: ASGI factory exposing `GET /api/v1/health/live`, `GET /api/v1/health/ready`, `GET /api/v1/config` (3 `core` ops) booting with **zero business modules, zero DB/Redis/AI external creds**.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/unit/test_core_foundation.py -q` passes (`HTTP 5xx = 0`).
    - Core-only boot returns `200` on `/api/v1/health/live`, `/api/v1/health/ready`, `/api/v1/config`.
    - Circular dependency manifest raises `StartupError`; prod config with `DEBUG=true` or `localhost` fails fast; disabled module omits routes from `/openapi.json`.

- [x] **T-1.2 — Async Database Foundation, Roles, Migrations & Outbox/Idempotency Primitives**
  - **Stages:** `STAGE 04`
  - **Prerequisites:** `T-1.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `alembic.ini`, `platform/packages/platform_db/**`, `platform/src/database/**`, `platform/migrations/env.py`, `platform/migrations/script.py.mako`, `platform/migrations/versions/core/**`, `tests/integration/test_database.py`
  - **Deliverables:**
    - SQLAlchemy 2 Async engine/session factory with pool budget math (`replicas * workers * (pool_size + max_overflow) + admin_reserve`), UTC-enforcing `TIMESTAMPTZ` `TypeDecorator` (preserving tzinfo on SQLite per `SC-10`), optimistic concurrency `version` column mixin, keyset cursor pagination helper `(created_at, id)`.
    - Dual-dialect readiness (`SC-01`, `SC-10`): PostgreSQL (`asyncpg` SQL/DDL templates with `REVOKE CONNECT FROM PUBLIC`, separate `owner`/`migrator`/`runtime` roles, `pgvector` extension hook, `UNIQUE NULLS NOT DISTINCT` helper) + SQLite Async test dialect (`render_as_batch=True`, `WAL` + `busy_timeout`; note `aiosqlite` cannot prove PG MVCC/`RLS`/`FOR UPDATE` -> `EXTERNAL_VERIFICATION_REQUIRED`).
    - **`alembic.ini` multi-branch setup (`SC-01`):** configure `version_locations` / recursive discovery in `platform/migrations/env.py` across module subdirs with per-module `branch_labels`; `T-3.5`/`T-5.5`/`T-7.4`/`T-8.4` create merge revisions so `alembic heads` always equals **1**.
    - Core tables & initial Alembic revision: `outbox`, `inbox` (`UNIQUE(consumer_name, event_id)`), `idempotency_keys` (`UNIQUE(principal, operation, key)` with `body_hash`, `state: in_progress|completed`, safe response snapshot), `feature_flags`.
    - Idempotency helper (`SC-12`): atomic `in_progress` row lock returning `409 IDEMPOTENCY_IN_PROGRESS` on concurrent duplicate, exact replay on equal `(key, body_hash)`, `409 IDEMPOTENCY_CONFLICT` on mismatched body hash; always evaluated **before** `If-Match`/version checks.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_database.py -q` passes (`HTTP 5xx = 0`).
    - Verify Alembic `upgrade head` and `downgrade base` -> `upgrade head` on clean SQLite test DB.
    - Verify idempotency replay returns identical response and body mismatch raises `409`; verify `inbox` unique constraint blocks duplicate `(consumer_name, event_id)`.

- [x] **T-1.3 — Dual Redis Layer (Cache & Control), ACL Namespaces & Graceful 503**
  - **Stages:** `STAGE 07`
  - **Prerequisites:** `T-1.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/cache/**`, `tests/unit/test_redis_dual.py`
  - **Deliverables:**
    - Separate `RedisCacheClient` (`allkeys-lru` contract, cache-aside, TTL + jitter, invalidation, `fill:{cacheKey}` 5s stampede lock) and `RedisControlClient` (`noeviction` + AOF contract, OTP atomic consume, atomic Lua rate-limiter scripts, cooldown keys, WS ticket store, Streams producer/consumer group wrapper).
    - Strict per-app namespace prefix `{env}:{app_id}:v4:*` + ACL policy generator (no `FLUSHALL`/`KEYS`/`CONFIG`).
    - Complete in-memory protocol-faithful fake backend for offline tests + live `redis.asyncio` adapter.
    - Outage semantics: Cache outage degrades gracefully to bounded DB read; Control outage fails fast with `503 SERVICE_UNAVAILABLE` for OTP/rate-limit/ticket paths.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/unit/test_redis_dual.py -q` passes.
    - Verify stampede single-flight lock, atomic OTP single-winner under `asyncio.gather` concurrency (20 concurrent attempts -> exactly 1 success), namespace isolation between `app_a` and `app_b`, and `503` on Control outage while Cache outage falls back.

- [x] **T-1.4 — Docker, PgBouncer, Nginx, Monitoring & Backup Production Templates**
  - **Stages:** `STAGE 02`, `STAGE 18` (infra templates), `STAGE 19` (infra templates)
  - **Prerequisites:** `T-1.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/infrastructure/**`, `platform/compose.yaml`, `platform/compose.dev.yaml`, `platform/compose.test.yaml`, `.env.example`, `tests/unit/test_infra_templates.py`
  - **Deliverables:**
    - Windows 11-compatible Docker Compose files (LF scripts, relative paths, invoke with `--env-file ../.env` per `SC-17`, non-root containers, resource limits `cpus`/`mem_limit`, internal networks, healthchecks, no public DB/Redis ports) supporting **lightweight** and **full** profiles.
    - `infrastructure/nginx/`: same-origin client (`/api/v1`) and `admin.{domain}` (`/api/v1/admin` + restricted health only), WSS Upgrade + 90s read timeout, dedicated upload route (`client_max_body_size`), `X-Accel-Redirect` internal location, zero duplicate CORS headers (`ADR-03`).
    - `infrastructure/postgres/`: role separation init script (`owner`/`migrator`/`runtime`, `REVOKE CONNECT`), **PgBouncer** transaction-pooling config (V5 high-ROI addition), `pgvector` Dockerfile.
    - `infrastructure/redis/`: dual `redis-cache.conf` (`allkeys-lru`) and `redis-control.conf` (`noeviction`, `appendonly yes`) + ACL templates.
    - `infrastructure/monitoring/`: Prometheus scrape config (low-cardinality labels), Alertmanager rules (`Operations.md` §5 thresholds), Grafana dashboards, OTel collector config.
    - `infrastructure/backup/`: `pgBackRest` config (`archive_timeout=60s`, RPO <= 5m, 3-2-1 encrypted retention) + restore-check runbook scripts (non-destructive, isolated network only).
    - Documented `.env.example` with placeholders only (zero real secrets).
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/unit/test_infra_templates.py -q` validates YAML/conf syntax, zero hardcoded secrets, zero duplicate CORS directives in Nginx, presence of PgBouncer & `archive_timeout=60`, and non-root `USER` in Dockerfiles.

---

### Wave 2 — Security, Auth/Sessions/MFA & Admin/Ops APIs *(Codex Phase 2: `STAGE 05, 06, 13 [core+ops]`)*

- [x] **T-2.1 — Security Middleware, Single-Owner CORS, CSRF, Audit & Observability Core**
  - **Stages:** `STAGE 05`, `STAGE 18` (app instrumentation core)
  - **Prerequisites:** `T-1.1`, `T-1.2`, `T-1.3`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/src/core/main.py`, `platform/src/security/**`, `platform/src/audit/**`, `platform/packages/platform_observability/**`, `platform/migrations/versions/audit/**`, `tests/security/test_security_cors_csrf.py`
  - **Deliverables:**
    - Mount outer ASGI CORS/headers/`MAX_BODY_BYTES` middleware directly into `platform/src/core/main.py` (`SC-06`), define `EncryptionProvider` port (`SC-07`), and add `audit` migration revision (`SC-06`).
    - Outer ASGI CORS middleware (`ADR-03`) enforcing exact allowlists (`WEB_ORIGINS`, `ADMIN_ORIGINS`, `WS_ALLOWED_ORIGINS`), `OPTIONS` preflight before auth, `Vary: Origin`, `Cache-Control: no-store` on private responses, and CORS headers on ALL `4xx`/`5xx` errors; reject wildcard/reflection/`null`.
    - Trusted Host & `TRUSTED_PROXY_IPS` validation, security headers (`X-Content-Type-Options: nosniff`, `CSP`, `X-Frame-Options`, `Referrer-Policy: no-referrer`), `MAX_BODY_BYTES=1MB` guard (bypassed only on dedicated upload route), SSRF URL validator.
    - CSRF token generator/validator (`X-CSRF-Token` bound to session), rate-limit dependency wired to `RedisControlClient` (`429` + `Retry-After` / `503` on outage).
    - Structured JSON logging + PII/secret redactor (`Authorization`, `Cookie`, OTP, API keys, callback query params) + Prometheus low-cardinality metrics registry (`app_id`, `env`, `route_template`, `method`, `status`, `version`, `provider`) + immutable-ready `audit_log` writer.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/security/test_security_cors_csrf.py -q` passes (`HTTP 5xx = 0`).
    - Assert allowed origin gets exact `Access-Control-Allow-Origin` on `OPTIONS`, `200`, `401`, `403`, `422`, `429`, `500`; disallowed/`null` origin gets rejected; `Authorization`/`Cookie`/OTP never appear in log output.

- [x] **T-2.2 — Identity, OTP, Argon2id, RS256 Rotation, Web/Native/Admin Sessions & RBAC**
  - **Stages:** `STAGE 06`
  - **Prerequisites:** `T-2.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/packages/platform_identity/**`, `platform/packages/platform_access/**`, `platform/src/identity/**`, `platform/src/authorization/**`, `platform/migrations/versions/identity/**`, `tests/security/test_auth_sessions.py`
  - **Deliverables:**
    - All **27 `core` auth/session operations** (exact non-obvious `operationId`s & codes per `SC-08`): `/me`, `/auth/csrf`, `/auth/register`, `/auth/login`, `/auth/refresh`, `/auth/logout`, `/auth/logout-all`, `/auth/reauth`, `/auth/sessions`, `/auth/sessions/{sid}`, `/auth/otp/request` (`202`), `/auth/otp/verify`, `/auth/otp/reset-proof`, `/auth/email/verify`, `/auth/password/forgot`, `/auth/password/reset`, `/auth/password/change`, `/auth/native/{login,otp/verify,refresh,logout (204, public)}`, `/admin/auth/csrf (panel_get_auth_csrf)`, `/admin/auth/login`, `/admin/auth/mfa`, `/admin/auth/refresh (panel_post_auth_refresh)`, `/admin/auth/logout (panel_post_auth_logout)`, `/admin/me`.
    - Anti-enumeration uniform responses on `register`/`forgot`/`otp/request`, lowercase/trim email normalization, single-use TTL-bound `reauth_token` & `reset_token`, and RFC 6238 TOTP time-step anti-replay helper backed by Redis Control (`SC-09`, `SC-18`).
    - Argon2id password hashing (15–128 chars, breach/common check, transparent rehash), `RS256` JWT signing with local `kid` verification (ban `jku`/`x5u` headers), key-rotation grace window, separate `aud` for client vs `{app_id}-admin`.
    - Opaque 32-byte refresh token HMAC storage, row-locked rotation (`7d` idle / `30d` max), **reuse commits full session family revocation BEFORE returning `401 REFRESH_REUSED`**.
    - Web (`__Host-rt` / `__Host-admin-rt`, `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`, `X-CSRF-Token`) vs Native (TLS JSON body, never reads web cookies).
    - Admin TOTP MFA (5m access, 30m idle / 8h max, out-of-band enrollment helper for CLI `D-08`).
    - All 7 `x-access` modes (`public`, `user`, `cookie`, `read`, `admin-session`, `admin`, `service`) + `AUTH_MODE` (`required`/`optional`/`public`) + exact `x-permission == operationId` + ownership enforcement.
    - Persian/Arabic digit normalization (`+989XXXXXXXXX`), single active OTP challenge per `(target, purpose)`, constant-time HMAC compare.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/security/test_auth_sessions.py -q` passes (`HTTP 5xx = 0`).
    - Verify concurrent refresh race (10 parallel calls with `R1`) yields 1 success + family revoked on reuse; verify cross-app `aud` & admin-vs-user JWT rejected; verify CSRF mismatch returns `403`; verify OTP verify race yields exactly 1 success.

- [x] **T-2.3 — Administration Backend (`core` 13 ops) & Operations Module (`ops` 5 ops)**
  - **Stages:** `STAGE 13` (core/ops subset), `STAGE 18` (ops health/metrics endpoints)
  - **Prerequisites:** `T-2.2`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/src/administration/**`, `platform/src/monitoring/**`, `platform/migrations/versions/admin/**`, `tests/integration/test_admin_ops.py`
  - **Deliverables:**
    - All **13 `core` admin operations**: `get_admin_dashboard`, `get_admin_users`, `get_admin_users_id`, `post_admin_users_id_status`, `post_admin_users_id_roles` (MFA `code` required), `post_admin_users_id_revoke`, `get_admin_roles` (strong `ETag: "{version}"`), `post_admin_roles` (`201`), `put_admin_roles_id` (note V4.0 lacks `If-Match`/`Idempotency-Key`/`code`; internal version check queued for V4.1+ hardening per `SC-09`), `get_admin_settings` (strong `ETag: "{version}"`), `post_admin_settings_key` (`If-Match` `428`/`412` + `Idempotency-Key` + MFA `code` + editable-key allowlist banning secrets/`DEBUG`), `get_admin_audit`, `get_admin_notifications` (uses typed `Protocol` port with empty default until `T-3.5` wiring per `SC-07`).
    - All **5 `ops` operations**: `get_admin_ops_health` (uses typed port wired in `T-3.5`), `get_admin_ops_metrics`, `get_admin_jobs` (uses typed port wired in `T-3.5`; clamp `limit <= 100` per `D-04`), `get_admin_flags`, `put_admin_flags_key` (preserve V4 `body.version` per `D-13`).
    - Enforce idempotency replay **before** `If-Match` check (`SC-12`). Enforce 5-role separation (`Product Manager`, `Support`, `Finance`, `Approver`, `Auditor`), ban self-promotion and deleting the last admin, require fresh TOTP `code` + anti-replay on MFA ops (`SC-09`), require `Idempotency-Key` on all required mutating admin ops, cursor pagination `(created_at, id)` (`default=20, max=100`), PII masking (zero raw OTP/secrets).
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_admin_ops.py -q` passes (`HTTP 5xx = 0`).
    - Verify Auditor cannot mutate; Support cannot change roles/settings; last-admin removal blocked; `post_admin_settings_key` with stale `If-Match` returns `412`; `get_admin_jobs?limit=999` clamped to `<= 100`.

---

### Wave 3 — Event Bus, Notifications, Full File Manager & Realtime *(Codex Phase 3: `STAGE 08, 09, 11, 12, 13 [notif+storage]`)*

- [x] **T-3.1 — Event Bus, Transactional Outbox, Inbox, Jobs & Lease-Based Scheduler**
  - **Stages:** `STAGE 08`
  - **Prerequisites:** `T-1.2`, `T-1.3`, `T-2.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/packages/platform_jobs/**`, `platform/src/events/**`, `platform/src/jobs/**`, `platform/src/scheduler/**`, `platform/migrations/versions/jobs/**`, `tests/integration/test_outbox_jobs.py`
  - **Deliverables:**
    - Versioned event envelope (`schema_version`, `event_id`, `topic`, `aggregate`, `resource_id`, `seq`, `version`, `occurred_at`, `data`).
    - Outbox relay publishing committed rows to Redis Streams (`jobs:core`, `jobs:storage_scan`, `jobs:storage_derivatives`), ACK only after consumer commit.
    - Consumer inbox deduplication (`UNIQUE(consumer_name, event_id)`), exponential backoff + jitter, retry budget, dead-letter queue (`DLQ`), failed-job inspection/recovery feed for `get_admin_jobs`.
    - Distributed scheduler using `lease_until` DB leases + lease renewal + graceful shutdown.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_outbox_jobs.py -q` passes.
    - Simulate worker crash after commit + redelivery -> handler executes side effect exactly once; exhausted retries route to DLQ; expired scheduler lease recovered by secondary worker.

- [x] **T-3.2 — Notification System (`SMS.ir`, `SMTP TLS`, Templates, Budgets & Push Gate)**
  - **Stages:** `STAGE 09`
  - **Prerequisites:** `T-3.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/packages/platform_notifications/**`, `platform/src/notifications/**`, `platform/migrations/versions/notifications/**`, `tests/integration/test_notifications.py`
  - **Deliverables:**
    - `POST /internal/notifications (post_internal_notifications)` `[service + Idempotency-Key]` — `1/1` `notifications` op. Resolves recipient contact from verified identity & allowed `template_id`; **OTP remains on direct internal port (never logged into generic HTTP notification history, `SC-18`)**.
    - `SMS.ir` adapter (`/v1/send/verify`, `x-api-key`, 10-digit mobile without `+98`, Persian/Arabic digit normalization, `status==1` acceptance tracking, `messageId`/`cost`, zero raw OTP logging) + `SMTP TLS` adapter (STARTTLS 587 / TLS 465, HTML + plain-text escaped templates, permanent bounce suppression) + isolated Mock/Sandbox adapters.
    - `push` channel explicitly gated behind `PUSH_ADAPTER_ENABLED=false` returning deterministic **`503 CHANNEL_DISABLED`** (`D-07`, `SC-18`).
    - Per-app hourly/daily sending budgets, cost accounting, and delivery history repository consumed by `GET /admin/notifications`.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_notifications.py -q` passes (`HTTP 5xx = 0`).
    - Verify zero real network calls in mock mode; verify Persian digits `۰۹۱۲۳۴۵۶۷۸۹` normalize correctly; verify `channel="push"` fails safely when disabled; verify raw OTP never logged.

- [x] **T-3.3a — File Manager V4.0 Strict Core (4 ops, Sync AV Cap, Adapters & Models)** *(split per HITL A3)*
  - **Stages:** `STAGE 11` (V4.0 strict baseline)
  - **Prerequisites:** `T-3.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share` vs `T-3.2`/`T-3.4`; sequential before `T-3.3b`)
  - **File Ownership:** `platform/packages/platform_storage/**`, `platform/src/storage/models.py`, `platform/src/storage/repository.py`, `platform/src/storage/schemas_v4.py`, `platform/src/storage/service_v4.py`, `platform/src/storage/router_v4.py`, `platform/src/storage/scanner.py`, `platform/migrations/versions/storage/**`, `tests/integration/test_storage_v4.py`
  - **Deliverables:**
    - **All 6 domain tables** (Ch. 17.2) in initial storage migration (`branch_labels="storage"`): `file_folders` (**PG `UNIQUE NULLS NOT DISTINCT (owner_id, parent_id, lower(name)) WHERE deleted_at IS NULL`** + `COALESCE` SQLite fallback), `files`, `file_versions`, `file_shares`, `storage_quotas`, `file_derivatives`.
    - **Review Fixes baked in:** `size >= 1` and `size <= MAX_FILE_SIZE_BYTES` validation (reject `0`/negative); `storage_quotas.used_bytes` sums **ALL non-purged `file_versions`** (+ configured heavy derivatives) + enforces `MAX_VERSIONS_PER_FILE`; strict `DELETE /files/{id}` = soft-delete ONLY (`D-14`; zero `?permanent=true`).
    - **All 4 strict V4.0 ops (exact `Upload`/`File`/`Ok`, `additionalProperties: false`):** `post_files_upload_url`, `post_files_id_confirm` (strict V4 sync AV capped by **`SYNC_AV_MAX_BYTES=26214400` (25 MiB)** and **`SYNC_AV_TIMEOUT_SEC=15`**, I/O outside open DB tx; returns `200 File` only when `clean`), `get_files_id`, `delete_files_id`.
    - Dual `StorageAdapter`: `LocalFilesystemAdapter` (`Path.resolve()` traversal block, HMAC token covering `file_id, version_id, object_key, mode, disposition, max_bytes, exp`, `X-Accel-Redirect` header support) + `S3CompatibleAdapter` (SigV4 locked `Content-Length` + `Content-Type`). ClamAV scanner interface + mock (`scan_state != clean` blocks download).
    - `Orphan GC` & `storage-reconcile` core helpers publishing `file.{uploaded,scanned,quarantined,versioned,deleted,purged}` to outbox.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_storage_v4.py -q` passes (`0 unexpected HTTP 5xx`).
    - Verify V4 `Upload`/`File` schemas have ZERO extra keys; `size=0`/`size=-5` rejected `422`; duplicate root folder names blocked; `> SYNC_AV_MAX_BYTES` rejected cleanly from sync confirm (directed to async route); `scan_state != clean` blocks `GET /files/{id}` (`409`/`423`); user A cannot access user B's files.

- [x] **T-3.3b — File Manager V4.1a (Async `202`, Metadata, Folders, Quotas, Admin & Internal)** *(split per HITL A3)*
  - **Stages:** `STAGE 11` (V4.1a), `STAGE 13` (storage admin subset)
  - **Prerequisites:** `T-3.3a`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`, after `T-3.3a`)
  - **File Ownership:** `platform/src/storage/schemas_v41a.py`, `platform/src/storage/service_v41a.py`, `platform/src/storage/router_v41a.py`, `tests/integration/test_storage_v41a.py`
  - **Deliverables:**
    - **Distinct additive async confirm (`HITL A3`):** `POST /files/{id}/confirm-async` (`202`, `Idempotency-Key`) scheduling ClamAV scan outside request worker via `jobs:storage_scan`, keeping `POST /files/{id}/confirm` strictly synchronous V4.
    - `GET /files`, `GET /files/{id}/metadata` (`ETag`/`If-None-Match` `304`), `PATCH /files/{id}` (`If-Match`), `POST /files/{id}/download-url`, `GET /files/{id}/content` (`Range`/`206`, RFC 5987, `nosniff`, `CSP: sandbox` on inline), **`POST /files/local-upload/{token}`** (`SC-03`), `folders` CRUD (cycle check, depth `<= 10`), `GET /files/quota`.
    - Admin & internal routes: `/admin/files`, `/admin/files/quarantine`, `/admin/files/{id}/quarantine/decision` (MFA `code` + `Idempotency-Key` + **mandatory fresh re-scan pass before `release`**, `SC-03`), `/admin/storage/{quotas,quotas/{scope_id},usage}`, `/internal/files/{id}/{download-url,metadata}`, `/internal/files/from-artifact`.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_storage_v41a.py -q` passes (`0 unexpected HTTP 5xx`).
    - Verify `POST /files/{id}/confirm-async` returns `202` + `scan_state`, transitions to `clean` via worker; `inline` streaming includes `Content-Security-Policy: sandbox` and `nosniff`; quarantine `release` fails if re-scan fails; `POST /files/local-upload/{token}` rejects tampered HMAC & oversized body; user A cannot access user B's folders/metadata.

- [x] **T-3.3c — File Manager V4.1b (Multipart, Versions, Trash/Purge, Shares, Derivatives, Legal Hold)** *(split per HITL A3)*
  - **Stages:** `STAGE 11` (V4.1b)
  - **Prerequisites:** `T-3.3b`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`, after `T-3.3b`)
  - **File Ownership:** `platform/src/storage/schemas_v41b.py`, `platform/src/storage/service_v41b.py`, `platform/src/storage/router_v41b.py`, `platform/src/storage/manifest.py`, `tests/integration/test_storage_v41b.py`
  - **Deliverables:**
    - Multipart (`initiate`/`complete`/`abort` with `>= 5 MiB` part rule & canonical lock order **`files` → `storage_quotas`** using `SELECT ... FOR UPDATE`), `versions` list & `restore`, `trash restore` & `POST /files/{id}/purge` (`If-Match` + `Idempotency-Key`, blocked by `legal_hold=true` or `retention_until > now()` -> `409`), `shares` CRUD + public `GET /files/shares/{token}` (`token_digest` HMAC + atomic `download_count`), `GET /files/{id}/preview` (`file_derivatives` worker stub `thumb_sm`/`thumb_md`).
    - Unified 13-element `storage` `ModuleManifest` (`manifest.py`) exposing V4.0 + V4.1a + V4.1b routers cleanly.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_storage_v41b.py -q` passes (`0 unexpected HTTP 5xx`).
    - Verify concurrent `multipart/complete` vs `abort` vs `Orphan GC` never double-frees `reserved_bytes`; version quota sum prevents bypass & `MAX_VERSIONS_PER_FILE` enforced; `legal_hold=true` blocks `purge` (`409`); revoked/expired share link rejected; share `max_downloads` enforced atomically.

- [x] **T-3.4 — Real-Time Infrastructure (`realtime` 2 ops + Authenticated WSS)**
  - **Stages:** `STAGE 12`
  - **Prerequisites:** `T-3.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/realtime/**`, `tests/integration/test_realtime_ws.py`
  - **Deliverables:**
    - `POST /realtime/tickets (stream_ticket)` `[user, 201]` & `POST /admin/realtime/tickets (admin_stream_ticket)` `[admin, 201]` (`2/2` `realtime` ops). Single-use random tickets (`expires_in <= 30s`, digest bound to `(principal_id, session_id, audience)` stored in Redis Control so user tickets can never open admin WSS; `503` if Redis Control down, `SC-08`, `SC-13`).
    - WSS endpoints `/api/v1/realtime/ws` & `/api/v1/admin/realtime/ws`: first-message `auth` within `5s` (no token in query string/logs), Origin validation, native ticket mode, `ready` frame, `subscribe`/`unsubscribe` with ownership check per topic/resource, **DB-persisted/epoch-prefixed monotonic `seq`** per `(topic, resource_id)` (never resets to `1` on Redis failover, `SC-13`), `event_id` dedup, 15m replay buffer, Pub/Sub fan-out + **`control.session_revoked` channel** for instant disconnect on logout/block (`SC-13`), explicit close codes (`4401` auth, `4403` forbidden/origin, `4408` slow/sync_required), heartbeat `25s` / timeout `60s`, `16 KiB` max frame, `50` subscriptions / `100` buffered events.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_realtime_ws.py -q` passes.
    - Verify reused ticket rejected; missing/invalid `auth` within `5s` closes socket; cross-user resource subscribe rejected; `seq` gap triggers `sync_required`; session revocation drops active socket.

- [ ] **T-3.5 — Wave 3 Sequential Wiring & Integration Checkpoint**
  - **Stages:** `STAGE 08–09, 11–12` integration
  - **Prerequisites:** `T-3.2`, `T-3.3c`, `T-3.4`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/src/registry/bootstrap.py`, `platform/migrations/env.py`, `platform/migrations/versions/merges/wave3_merge.py`, `docs/PROGRESS.md`, `docs/RESUME.md`, `tests/integration/test_wave3_wiring.py`
  - **Deliverables:** Register `notifications`, `storage`, `realtime` manifests into `bootstrap.py`, inject concrete jobs/notifications/health ports into `administration`/`monitoring` (`SC-07`), create Alembic merge revision joining parallel Wave 3 branch heads (`SC-01`), update `PROGRESS.md`/`RESUME.md` (`SC-17`), verify `file.changed` -> WSS event flow, run Wave 1–3 regression.
  - **Executable Acceptance Specs:**
    - `alembic heads` returns **exactly 1 head** and `alembic upgrade head` succeeds cleanly (`SC-01`, `SC-16`).
    - `.venv\Scripts\pytest.exe tests/integration/test_wave3_wiring.py -q` passes: asserts disabled `storage`/`realtime` omits routes from `/openapi.json`, `GET /admin/notifications` & `GET /admin/jobs` return real wired records, `file.scanned` publishes to WSS subscriber, and `HTTP 5xx = 0`.

---

### Wave 4 — Generic Payment Infrastructure *(Codex Phase 4: `STAGE 10, 13 [billing]`)*

- [ ] **T-4.1 — Payment Intents, 3 Provider Adapters, Reconciliation & Refunds (`billing` 11 ops)**
  - **Stages:** `STAGE 10`, `STAGE 13` (billing subset)
  - **Prerequisites:** `T-3.5`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/packages/platform_payments/**`, `platform/src/billing/**`, `platform/migrations/versions/billing/**`, `platform/src/registry/bootstrap.py`, `platform/migrations/env.py`, `tests/integration/test_billing_payments.py`
  - **Deliverables:**
    - All **11 `billing` operations**: `get_payments_providers`, `get_payments_callback_provider` (`303`), `post_internal_intents`, `post_intents_id_payments`, `get_intents_id_status`, `get_admin_payments`, `get_admin_payments_id`, `post_admin_payments_id_reconcile`, `post_admin_payments_id_refunds` (MFA `code` required, `SC-09`), `get_admin_refunds`, `post_admin_refunds_id_decision` (MFA `code` required, `SC-09`).
    - Strictly generic `payment_intents` (enforce `intent.subject == user_id` ownership check per `SC-11`; zero carts/orders/subscriptions/coins), `payment_attempts`, `payment_events`, `refunds`.
    - **`integer IRR` (`ADR-04`)** + **`D-14` / `SC-11` fixes:** reject `amount <= 0`, cap `amount`/`refunded <= 9007199254740991` (`2^53-1`), enforce per-provider min/max. `UNIQUE(issuer, reference)` on intents; `UNIQUE(provider, merchant_alias, provider_token)` on attempts; max 1 open attempt per intent; never downgrade `paid`.
    - **3 Provider Adapters (+ Mock):**
      - `ZarinPal V4` (`code==100` verified, `code==101` already verified reconciled against local receipt only).
      - `Zibal` (`result==100`/`201`, `trackId` stored as exact string, reject sandbox merchant `zibal` in prod).
      - `NextPay` (`code==-1` token, isolated `IRR -> IRT` division rejecting non-divisible by 10 without rounding, `code==0` verify within **10m** deadline, separate refund `yes_money_back`/`-90` within **20m** deadline; **approved HITL A4: `>20m` NextPay refunds route to `manual_required` Finance ops queue**).
    - **Late verified payments (`HITL A4`):** verified payments arriving after `intent.expires_at` transition to `paid` and emit **`payment.late_paid`** to outbox for product reconciliation (never silently dropped or auto-refunded).
    - Callback redirects `303` to fixed `/checkout/result?intent_id=...` (**stripping provider params `Authority`, `trackId`, `trans_id`, `amount` from URL & logs**, `SC-11`; callback NEVER marks paid without server verify!).
    - Provider circuit breaker backed by **Redis Control** (in-process fallback with warning if Redis unavailable, `SC-11`; `>= 30` reqs / `5m` & `> 20%` technical errors -> `60s` pause on new initiations only; `verify` & `reconcile` continue every `60s`).
    - Two-person MFA refund workflow (requester != approver, `SELECT ... FOR UPDATE` on `payment` summing `requested|approved|submitted|unknown|completed` `<= paid`, **ban blind retry on `unknown` refund**, fresh TOTP `code` on both requester & approver per `SC-09`/`SC-11`).
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_billing_payments.py -q` passes (`HTTP 5xx = 0`).
    - Verify duplicate callback, callback vs reconcile race, `paid` downgrade prevention, NextPay non-divisible-by-10 rejection, NextPay 10m deadline alert, `amount=0` rejected, self-approved refund blocked, refund exceeding paid rejected, and `outbox` receipt written in same transaction.

---

### Wave 5 — API Bridge, Read-Only MCP, AI Gateway & Knowledge/RAG *(Codex Phase 5: `STAGE 14–17`)*

- [ ] **T-5.1 — API Bridge & Scoped Cross-App Delegation (`bridge` 6 ops)**
  - **Stages:** `STAGE 14`
  - **Prerequisites:** `T-4.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/bridge/**`, `platform/migrations/versions/bridge/**`, `tests/integration/test_bridge.py`
  - **Deliverables:**
    - All **6 `bridge` operations**: `get_bridge_tools`, `post_bridge_invoke`, `get_admin_connections`, `post_admin_connections`, `post_admin_connections_id_accept` (MFA `code` required, `SC-09`), `delete_admin_connections_id`.
    - Default-deny deployment registry (`BRIDGE_ENABLED=false` default, `BRIDGE_TRUSTED_ISSUERS`, SSRF-proof — zero user-supplied target host).
    - One-way `grants` table (`version` internal column added, **hidden from V4 `Grant` JSON response** per `additionalProperties: false`, `SC-12`; `source != target`, max grant TTL enforced; active/retention filter on `get_admin_connections`).
    - 5-minute `client_credentials` service token (`aud=target`, minimal scopes; **NEVER forward source user JWT**; zero email/mobile identity merging; zero inherited admin role).
    - `POST /bridge/invoke`: single-parse `arguments_json` via `json.loads(..., object_pairs_hook=...)` rejecting duplicate keys (`SC-12`), `<= 16 KiB`, strict JSON Schema validation, 6-point re-check at destination, sanitized `data_json` output, fail-closed on uncertainty.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_bridge.py -q` passes.
    - Verify unapproved/expired/revoked grant rejected; duplicate JSON keys or `> 16 KiB` `arguments_json` rejected; user JWT forwarded to target rejected; destination admin role never inferred from source.

- [ ] **T-5.2 — Read-Only MCP Server (`/mcp` Streamable HTTP — 10/10 `MCP.json` Tools)**
  - **Stages:** `STAGE 15`
  - **Prerequisites:** `T-4.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/mcp/**`, `tests/contracts/test_mcp_server.py`
  - **Deliverables:**
    - `/mcp` Streamable HTTP JSON-RPC endpoint (`initialize`, `initialized`, `tools/list`, `tools/call`; `MCP_ENABLED=false` default) using the **official `mcp` SDK** pinned in `pyproject.toml` `[mcp]` extra (no divergent custom prod fallback; mark live SDK check `EXTERNAL_VERIFICATION_REQUIRED` if wheel absent offline, `SC-19`). Uses runtime `operationId` service-dispatcher port injected in `T-5.5` (`SC-07`).
    - All **10 read-only tools** from `docs/contracts/MCP.json` (`SC-22`): `get_config`, `get_payments_providers`, `get_ai_usage`, `get_admin_ai_usage`, `get_admin_ops_health`, `get_admin_ops_metrics`, `get_intents_id_status` (**masked status/reference only — strip `redirect_url`/sensitive fields**), `get_admin_jobs` (clamp `limit <= 100`), `get_admin_flags`, `post_knowledge_search` (**fresh per-request UUID** `Idempotency-Key` injected internally so idempotency never bypasses Read-ACL Lockout, `SC-02`, max `5` excerpts clamped silently per `SC-18`).
    - OAuth 2.1 Resource Server + PKCE + `MCP_ALLOWED_ORIGINS` check + scope `read:{operationId}` (unauthorized tools hidden from `tools/list` AND blocked on `tools/call`).
    - Hard bans: zero SQL, zero shell, zero raw credentials, zero unrestricted files, zero mutating ops. *(Note: `outputSchema`/`structuredContent` deferred to V4.1+ per `SC-21`.)*
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/contracts/test_mcp_server.py -q` passes.
    - Verify 10/10 `MCP.json` tool names match `OpenAPI.json` `operationId`s; unauthorized tools excluded from `tools/list`; `post_knowledge_search` succeeds without client-supplied `Idempotency-Key`; `get_intents_id_status` masks sensitive fields; `limit=999` clamped.

- [ ] **T-5.3 — Optional AI Gateway, Atomic Budget & HITL Proposals (`ai` 10 ops)**
  - **Stages:** `STAGE 16`
  - **Prerequisites:** `T-4.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/ai/**`, `platform/src/approvals/**`, `platform/migrations/versions/ai/**`, `tests/integration/test_ai_gateway.py`
  - **Deliverables:**
    - All **10 `ai` operations**: `post_ai_runs` (`202`), `get_ai_runs_id`, `post_ai_runs_id_cancel`, `get_ai_usage`, `post_admin_ai_runs` (`202`), `get_admin_ai_runs_id`, `get_admin_ai_usage`, `get_admin_ai_proposals` (retention/active cap for V4 review finding), `get_admin_ai_proposals_id`, `post_admin_ai_proposals_id_decision` (RFC 8785 canonical `digest` + `pending`/`expires_at` guard + `requester != approver` for admin runs + MFA `code` + `Idempotency-Key`, `SC-09`, `SC-12`).
    - Optional adapters (zero key required for core boot, `AI_ENABLED=false` default): `Gemini`, `OpenAI-compatible`, `OpenRouter`, `Local endpoint`, + isolated `Mock` adapter (zero paid calls in dev/test).
    - Strict 4-value `task` enum enforced (`summarize`, `explain_metrics`, `search_knowledge`, `draft_report` per `D-06`), `AI_EXTERNAL_DATA=false` privacy gate, `AI_LOG_CONTENT=false`, `AI_MAX_STEPS=4`, `AI_TOOL_LIMIT=6`, `AI_TIMEOUT_SEC=45`, `AI_MAX_INPUT=8192`, `AI_MAX_OUTPUT=1024`.
    - Single-statement conditional SQL budget reserve (`SC-12`), `NUMERIC(18,6)` / micro-USD cost storage (never `float`), `SELECT ... FOR UPDATE` on `cancel` vs worker finish (`AI_DAILY_TOKENS=0` / `AI_MONTHLY_COST_LIMIT=0` = paid calls blocked; timeout holds uncertain reservation until reconciled), controlled same-tier fallback, `503 AI_UNAVAILABLE` isolation (core REST unaffected), lightweight WS `ai.run.changed` events (no raw answer text). *(Note: `GET /ai/runs` and `POST /admin/ai/runs/{id}/cancel` deferred to V4.1+ per `SC-21`.)*
    - HITL hard bans: AI can never execute payments, send user messages, alter roles, or restore DB.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_ai_gateway.py -q` passes (`HTTP 5xx = 0` except intentional `503 AI_UNAVAILABLE` outage test).
    - Verify core boots with `AI_ENABLED=false` and zero AI keys; verify zero budget blocks paid calls; verify timeout retains reservation; verify altered `digest` or expired proposal fails MFA decision; verify unknown `task` returns `422`.

- [ ] **T-5.4 — Knowledge & RAG Engine (`knowledge` 3 V4 ops + V4.1+ list + Prompt-Injection Defense)**
  - **Stages:** `STAGE 17`
  - **Prerequisites:** `T-3.5`, `T-4.1`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/knowledge/**`, `platform/migrations/versions/knowledge/**`, `tests/integration/test_knowledge_rag.py`
  - **Deliverables:**
    - All **3 V4 `knowledge` ops** + V4.1+ `GET /knowledge/documents`: `post_knowledge_documents`, `delete_knowledge_documents_id`, `post_knowledge_search` (silently clamp `limit` to `min(limit, 5)` reranked excerpts per `D-04`, `SC-18`; excluded from replayable `idempotency_keys` per `SC-02`). *(Note: structured citation fields on `Answer` deferred to V4.1+ per `SC-21`.)*
    - `pgvector` schema template (`VECTOR_DIM`, `EMBEDDING_MODEL`, `INDEX_VERSION`, shadow-index atomic swap + rollback) + pure-Python cosine/lexical hybrid test backend with **Persian Unicode normalization** (`ی`/`ک`, ZWNJ per `SC-18`) for offline SQLite runs.
    - Strict ingestion gate from `storage`: reject any `file_id` where `scan_state != "clean"` or `deleted_at IS NOT NULL`.
    - Sandboxed subprocess text extraction with explicit memory/timeout caps (strip HTML comments, hidden metadata, zero-size text, unbalanced Unicode Bidi overrides, `SC-18`), `500`-token / `75`-overlap chunking, provenance binding (`file_id`, `version`, `page`, `chunk_id`, `acl_scope`).
    - **Pre-retrieval AND Post-retrieval ACL enforcement**; subscribe to `file.deleted`, `file.quarantined`, **`file.versioned`** (shadow re-index), and **`file.share.*`** (ACL sync) outbox events (`SC-02`). On `delete_knowledge_documents_id` or `file.deleted`/`quarantined`: commit **`is_locked_out=true` Read-ACL Lockout FIRST + purge search/idempotency caches synchronously**, then purge chunks/vectors.
    - Insufficient evidence returns `"اطلاعات کافی نیست"`; retrieved text strictly wrapped as untrusted data delimiters.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/integration/test_knowledge_rag.py -q` passes.
    - Verify quarantined/pending/deleted file rejected at ingestion; user B gets zero excerpts from user A's docs; indirect prompt injection string inside doc cannot trigger tools or alter output policy; Persian fixed eval suite records TTFT, groundedness, zero-leak, and zero-injection metrics.

- [ ] **T-5.5 — Wave 5 Sequential Wiring & Integration Checkpoint**
  - **Stages:** `STAGE 14–17` integration
  - **Prerequisites:** `T-5.1`, `T-5.2`, `T-5.3`, `T-5.4`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/src/registry/bootstrap.py`, `platform/migrations/env.py`, `platform/migrations/versions/merges/wave5_merge.py`, `docs/PROGRESS.md`, `docs/RESUME.md`, `tests/integration/test_wave5_wiring.py`
  - **Deliverables:** Wire `bridge`, `mcp`, `ai`, `knowledge` manifests into `bootstrap.py`, inject runtime `operationId` dispatcher into `mcp` (`SC-07`), create Alembic merge revision joining parallel Wave 5 branch heads (`SC-01`), update `PROGRESS.md`/`RESUME.md` (`SC-17`), verify disabled-by-default flags omit all 4 modules from `/openapi.json`, verify `storage` -> `knowledge` -> `ai` -> `mcp` mocked flow.
  - **Executable Acceptance Specs:**
    - `alembic heads` returns **exactly 1 head** and `alembic upgrade head` succeeds cleanly (`SC-01`, `SC-16`).
    - `.venv\Scripts\pytest.exe tests/integration/test_wave5_wiring.py -q` passes: asserts disabled modules omit routes from `/openapi.json`, `post_knowledge_search` via MCP reflects immediate `file.deleted` lockout (zero stale idempotency replay, `SC-02`), and `HTTP 5xx = 0`.

---

### Wave 6 — CLI Generator, SDK/Contract Docs, Full Testing, Performance & Final Review *(Codex Phase 6: `STAGE 20–24` + V5 High-ROI Tooling)*

- [ ] **T-6.1 — CLI (`cli.py` 13+ Commands incl. `doctor` & SDK Generator) & Empty App Template**
  - **Stages:** `STAGE 20`, V5 Ch. 7 high-ROI (`CLI Doctor`, `Angular/Flutter/Python SDK Generator`)
  - **Prerequisites:** `T-5.5`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/cli.py`, `platform/templates/**`, `platform/scripts/**`, `tests/unit/test_cli_generator.py`
  - **Deliverables:**
    - All **13 `STAGE 20` CLI commands**: `create-app` (empty scaffold, zero example apps/business tables), `list-apps`, `list-modules`, `enable-module`, `disable-module`, `validate-config`, `generate-secrets`, `migrate`, `health-check`, `backup`, `restore-check`, `generate-openapi`, `generate-client` (**thin alias over `generate-sdk`, `SC-19`**).
    - **Plus V5 high-ROI additions:** `doctor` (checks Python version, env/secrets sanity, Redis/DB config, Nginx CORS duplication, port conflicts) and `generate-sdk --target angular|flutter|python` (emits typed interfaces/services from OpenAPI).
    - Helper `enroll-admin-mfa` (`D-08`) for out-of-band TOTP provisioning.
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/unit/test_cli_generator.py -q` passes.
    - Execute `create-app` into temp dir -> verify empty scaffold boots health/config; run `doctor`, `generate-openapi`, and `generate-sdk --target angular|flutter|python` into temp dirs and assert valid output.

- [ ] **T-6.2 — Frontend Integration Docs, Postman Collection & OpenAPI/MCP Contract Diff**
  - **Stages:** `STAGE 21`, V5 Ch. 7 (`API Contract Diff`)
  - **Prerequisites:** `T-5.5`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/docs/**`, `tests/contracts/test_openapi_contract_parity.py`
  - **Deliverables:**
    - **Two distinct exported specs (`SC-08`):** (a) **V4.0 strict parity export** verified byte-semantically against `docs/Backend_Core_OpenAPI.json` (82 paths, 85 ops, 43 schemas with 42 `additionalProperties: false` + `StreamTicket` exception, 25 `Idempotency-Key`, 1 `If-Match`, 35 `x-permission == operationId`, `panel_*` IDs, exact `201`/`202`/`204`/`303` codes); and (b) **V4.1 tightened additive export** tagging `realtime` ops (`D-03`), tightening `limit` (`D-04`), `size>=1`, `amount>=1`, `D-13`/`D-14`, cursor pagination on `proposals`/`connections`, and `put_admin_roles_id` hardening note (`SC-09`).
    - Route index, request/response JSON examples, error catalog, permission matrix, Postman collection, Angular/Flutter/Admin/WS/MCP/AI/CORS/Payment/File-Upload integration guides, Windows PowerShell startup guide.
    - Automated `OpenAPI` + `MCP` contract diff script comparing live-generated specs vs `docs/Backend_Core_OpenAPI.json` and raw **`docs/contracts/MCP.json`** (`SC-22`).
  - **Executable Acceptance Specs:**
    - `.venv\Scripts\pytest.exe tests/contracts/test_openapi_contract_parity.py -q` passes: confirms **85/85** V4.0 operations present, zero breaking schema drift on V4 `Upload`/`File`/`Ok`, and `10/10` MCP tool parity.

- [ ] **T-6.3 — Security/Isolation Suite, Load/SLO Benchmarks & Final Coverage Matrix**
  - **Stages:** `STAGE 22`, `STAGE 23`, `STAGE 24`
  - **Prerequisites:** `T-6.1`, `T-6.2`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `tests/security/test_isolation_concurrency.py`, `tests/performance/test_load_slo.py`, `platform/artifacts/**`, `docs/IMPLEMENTATION_MATRIX.md`, `docs/TEST_RESULTS.md`, `docs/KNOWN_ISSUES.md`, `docs/DECISIONS.md`, `docs/WALKTHROUGH.md`, `docs/PROGRESS.md`, `docs/RESUME.md`
  - **Deliverables:**
    - Dual-app fixture isolation suite (reject cross-app JWT, admin cookie, file ID, Redis prefix, bridge grant, RAG vector).
    - Full concurrency/chaos suite (OTP race, refresh reuse race, payment callback/reconcile race, file multipart/GC race, Redis Control outage `503`, WS reconnect/gap, AI `503` isolation, backup/restore-check dry run).
    - Reproducible local load benchmark (`10`/`50`/`100 VU`, `70% read / 20% write / 10% sensitive` mix, explicitly labeled **`LOCAL_SQLITE_ONLY`**, `SC-10`) recording **actual measured** RPS, `p50`/`p95`/`p99` for Read (`p95 < 200ms`, `p99 < 600ms`), internal Write (`p95 < 400ms`), WS latency (`p95 < 1s`), zero duplicate financial effects, zero cross-app leaks. Never claim unmeasured numbers.
    - Complete `docs/IMPLEMENTATION_MATRIX.md` + `docs/RESUME.md` + `docs/TEST_RESULTS.md` + `docs/KNOWN_ISSUES.md` + `docs/DECISIONS.md` + `docs/WALKTHROUGH.md` + `docs/PROGRESS.md` (`SC-17`), mapping every `STAGE 00`–`24`, 85/85 V4 ops, 10/10 MCP tools, Ch. 17 File Manager ops, and `D-01`–`D-14` with honest status (`VERIFIED` vs `EXTERNAL_VERIFICATION_REQUIRED` for live Docker PG/Redis/pgBackRest/S3/ClamAV/external providers).
  - **Executable Acceptance Specs:**
    - Full repo gate: `.venv\Scripts\ruff.exe check platform tests`, `.venv\Scripts\mypy.exe platform`, `.venv\Scripts\python.exe -m compileall -q platform`, `.venv\Scripts\pytest.exe -q` — all pass (`0 unexpected HTTP 5xx`).

---

## 4. Release 2 — `V5.0 Platform Multiplier` *(Post-V4 Stability)*

### Wave 7 — Webhooks, Intra-App Multi-Tenancy, Plugin SDK & AI/Security Hardening

- [ ] **T-7.1 — Outgoing Webhook Engine (Subscriptions, HMAC, Retry & Replay)**
  - **Stages:** V5.0 (`Backend_Core_V5_Codex.md` §6)
  - **Prerequisites:** `T-6.3`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/webhooks/**`, `platform/migrations/versions/webhooks/**`, `tests/integration/test_webhooks.py`
  - **Deliverables:**
    - Outgoing webhook subscriptions built on existing transactional `outbox` (`event_type` filters, HTTPS-only URLs with **connect-time IP-pinned SSRF guard, `follow_redirects=False`, RFC1918/link-local/IPv6-mapped IP block** preventing DNS rebinding per `SC-14`, per-subscription HMAC-SHA256 signing secret encrypted via `EncryptionProvider` port wired in `T-7.4` per `SC-07`, rotation window).
    - Replay-resistant headers (`X-Webhook-Timestamp`, `X-Webhook-Id` per `SC-14`), payload redaction, delivery attempts log, exponential backoff retry, circuit breaker per dead endpoint, manual & filtered replay API, admin/user scoped management routes.
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/integration/test_webhooks.py -q` passes; verify HMAC signature validation, private-IP SSRF rejection, retry/DLQ, and replay idempotency.

- [ ] **T-7.2 — Intra-App Multi-Tenancy (RLS) & Plugin SDK**
  - **Stages:** V5.0 (`Backend_Core_V5_Codex.md` §1)
  - **Prerequisites:** `T-6.3`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/tenancy/**`, `platform/packages/platform_plugin_sdk/**`, `platform/migrations/versions/tenancy/**`, `tests/integration/test_tenancy_plugins.py`
  - **Deliverables:**
    - Strictly **intra-app** B2B multi-tenancy (multiple orgs inside one product's dedicated DB — **NEVER merges different products into one DB**): optional `tenant_id` claim in JWT, Redis key prefix segment, **PgBouncer-safe PostgreSQL `FORCE ROW LEVEL SECURITY` DDL** using fail-closed `NULLIF(current_setting('app.current_tenant_id', true), '')::uuid`, nullable/default expand-contract `tenant_id` backfill migration, tenant-scoped unique indexes (`storage_quotas`, `idempotency_keys`, `file_folders`), and query filter enforcement on SQLite test dialect (`SC-04`).
    - Stable `Plugin SDK` formalizing the 13-element `ModuleManifest` into an external-package contract (explicit **`PLUGINS_ENABLED` allowlist** entry-points discovery per `SC-04`, API version compatibility check, `API Versioning` helper for `/api/v2` coexistence, isolated plugin config schema).
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/integration/test_tenancy_plugins.py -q` passes; verify tenant A cannot read/write tenant B records or cache keys; verify sample temporary plugin loads/unloads cleanly without altering core code.

- [ ] **T-7.3a — AI Governance Pack (`Prompt Registry`, `PII Redaction`, `AI Guardrails`)** *(split per `SC-15`)*
  - **Stages:** V5.0 (`Backend_Core_V5_Codex.md` §2)
  - **Prerequisites:** `T-6.3`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/ai_governance/**`, `platform/migrations/versions/ai_gov/**`, `tests/security/test_v5_ai_governance.py`
  - **Deliverables:**
    - Versioned `Prompt Registry` (resolving `D-06` `/admin/ai/prompts` & `/admin/ai/models`).
    - **Iranian + generic `PII Redaction` pipeline (`SC-20`):** 10-digit `کد ملی` checksum validation, `+989`/Persian mobile, 26-char `IR` Sheba, 16-digit Luhn card, email, JWT/API keys — applied unconditionally BEFORE external LLM calls.
    - `AI Guardrails` (input/output schema & policy checks).
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/security/test_v5_ai_governance.py -q` passes; verify Iranian PII patterns masked prior to mock LLM call and blocked output schemas rejected.

- [ ] **T-7.3b — Security Hardening Pack (`API Keys`, `Kill Switch`, `AES-256-GCM`, `Audit Chain`)** *(split per `SC-15`)*
  - **Stages:** V5.0 (`Backend_Core_V5_Codex.md` §4)
  - **Prerequisites:** `T-6.3`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/security_v5/**`, `platform/migrations/versions/v5_sec/**`, `tests/security/test_v5_security_pack.py`
  - **Deliverables:**
    - `API Key Management` (prefix, 32B random shown once, HMAC digest, scopes, expiry, revoke, last_used; dedicated header, banned from MFA-gated admin ops per `SC-20`).
    - Emergency `Kill Switch` (instant feature/provider/integration cutoff audited with MFA, **`<= 2s` cross-replica Pub/Sub propagation & fail-closed cache**, `SC-20`).
    - `Field-Level Encryption` implementing `EncryptionProvider` (**`AES-256-GCM` envelope DEK/KEK + `key_id` prefix** + rotation metadata, `SC-20`).
    - `Immutable Audit Chain` serialized via dedicated **`audit_chain_head` row with `SELECT ... FOR UPDATE`** (prevents concurrent SHA-256 fork races, `SC-05`) + expand-contract backfill for existing V4 `audit_log` rows.
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/security/test_v5_security_pack.py -q` passes; verify concurrent audit appends never fork the SHA-256 chain; verify altered row breaks verification; verify Kill Switch halts target within `<= 2s`; verify `AES-256-GCM` round-trip & key rotation.

- [ ] **T-7.4 — Wave 7 Wiring & V5.0 Regression Checkpoint**
  - **Stages:** V5.0 integration
  - **Prerequisites:** `T-7.1`, `T-7.2`, `T-7.3a`, `T-7.3b`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/src/registry/bootstrap.py`, `platform/migrations/env.py`, `platform/migrations/versions/merges/wave7_merge.py`, `docs/PROGRESS.md`, `docs/RESUME.md`, `tests/integration/test_wave7_v50.py`
  - **Deliverables:** Wire `webhooks`, `tenancy`, `ai_governance`, `security_v5` into `bootstrap.py`, inject `AES-256-GCM` `EncryptionProvider` into `webhooks` (`SC-07`), create Alembic merge revision joining parallel Wave 7 branch heads (`SC-01`), update `PROGRESS.md`/`RESUME.md` (`SC-17`), verify disabled-by-default flags preserve V4.0/V4.1 behavior, run full regression.
  - **Executable Acceptance Specs:**
    - `alembic heads` returns **exactly 1 head** and `alembic upgrade head` succeeds cleanly (`SC-01`, `SC-16`).
    - `.venv\Scripts\pytest.exe tests/integration/test_wave7_v50.py -q` passes: asserts disabled V5.0 modules omit routes from `/openapi.json`, webhook secret encrypted at rest via `EncryptionProvider`, and `HTTP 5xx = 0`.

---

## 5. Release 3 — `V5.1 Automation & Fleet`

### Wave 8 — Workflow Engine, Read-Only Control Plane & AI Agents/Eval/Semantic Cache

- [ ] **T-8.1 — Lightweight Workflow Engine (PostgreSQL + Redis Streams)**
  - **Stages:** V5.1 (`Backend_Core_V5_Codex.md` §3)
  - **Prerequisites:** `T-7.4`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/workflows/**`, `platform/migrations/versions/workflows/**`, `tests/integration/test_workflows.py`
  - **Deliverables:**
    - Declarative DAG workflow definitions (versioned, immutable once active) supporting event triggers, conditions, sequential & parallel branches (**recursion/depth/fanout caps + explicit `all`/`any` join semantics**, `SC-14`), scheduled actions, pause/resume, human approval step (reusing `approvals`), **per-step idempotency key**, automatic retry, compensating rollback actions (**with failed-compensation DLQ**), HTTP/MCP/AI step executors (reusing existing policy/SSRF/budget checks).
    - Execution history & crash recovery backed by PostgreSQL state + Redis Streams (`Temporal` adapter boundary documented as future scale-out option).
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/integration/test_workflows.py -q` passes; verify parallel step execution, conditional branching, pause/resume on approval, retry + compensation rollback, and worker restart recovery.

- [ ] **T-8.2 — Read-Only Central Control Plane & Pull-Based Signed Policies**
  - **Stages:** V5.1 (`Backend_Core_V5_Codex.md` §8)
  - **Prerequisites:** `T-7.4`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/control_plane/**`, `tests/integration/test_control_plane.py`
  - **Deliverables:**
    - Strictly **read-only telemetry & fleet aggregator** (mTLS service auth; zero direct write access into product user/private DBs or direct security policy push — eliminates God-Mode blast radius).
    - Aggregates active apps, health, CPU/RAM/storage, request counts, DB/Redis/backup status, SMS/email/AI token cost, enabled modules, versions, and error summaries.
    - Pull-based **asymmetric-signed (`Ed25519`/`RS256`, never HMAC) policy manifest** endpoint + opt-in app-side pull client verifying signature, **`expires_at`**, and **monotonic `policy_version` anti-rollback** before applying allowed local policies (`SC-14`).
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/integration/test_control_plane.py -q` passes; verify private user payloads never leave product app; verify forged/unsigned policy manifest rejected.

- [ ] **T-8.3 — AI Agent Registry, Evaluation & Strict-ACL Semantic Cache**
  - **Stages:** V5.1 (`Backend_Core_V5_Codex.md` §2)
  - **Prerequisites:** `T-7.4`
  - **Model Tier:** `inherit` | **Execution Mode:** Parallel (`Workspace: share`)
  - **File Ownership:** `platform/src/ai_agents/**`, `platform/migrations/versions/ai_agents/**`, `tests/integration/test_ai_agents_eval.py`
  - **Deliverables:**
    - `AI Agent Registry` (internal/external agent metadata, allowed tool/MCP allowlist, token budget, owner, active version).
    - `AI Evaluation & Model Benchmarking` harness (latency, cost, schema validity, Persian groundedness, refusal/ACL-leak assertions).
    - **`Semantic Cache` (STRICT security gate, `SC-14`):** **default-deny `public_only` classification**; key strictly bound to `(app_id, tenant_id_or_sentinel, principal_acl_hash, prompt_version, model_id, knowledge_epoch, privacy_tier == "public_only")`, tracking `source_doc_ids` for instant invalidation on RAG delete/update, plus cache-poisoning guard (never cache low-confidence/error/ungrounded outputs). Private/PII prompts **bypass semantic cache unconditionally** — zero cross-user or cross-tenant leakage.
  - **Executable Acceptance Specs:** `.venv\Scripts\pytest.exe tests/integration/test_ai_agents_eval.py -q` passes; verify identical query from two different ACL scopes or private tier NEVER returns a cached hit from another user/tenant; verify benchmark report outputs measured values.

- [ ] **T-8.4 — Wave 8 Wiring & Final V5.1 Regression Checkpoint**
  - **Stages:** V5.1 integration
  - **Prerequisites:** `T-8.1`, `T-8.2`, `T-8.3`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/src/registry/bootstrap.py`, `platform/migrations/env.py`, `platform/migrations/versions/merges/wave8_merge.py`, `docs/PROGRESS.md`, `docs/RESUME.md`, `tests/integration/test_wave8_v51.py`
  - **Deliverables:** Wire `workflows`, `control_plane`, `ai_agents` into `bootstrap.py` and Alembic `env.py`; create Alembic merge revision joining parallel Wave 8 branch heads (`SC-01`); update `PROGRESS.md`/`RESUME.md` (`SC-17`); verify zero regression across V4.0/V4.1/V5.0/V5.1.
  - **Executable Acceptance Specs:**
    - `alembic heads` returns **exactly 1 head** and `alembic upgrade head` succeeds cleanly (`SC-01`, `SC-16`).
    - Full suite `.venv\Scripts\pytest.exe -q` passes (`HTTP 5xx = 0`); asserts disabled V5.1 modules omit routes from `/openapi.json`, RAG delete invalidates semantic cache via `knowledge_epoch`, and forged/rolled-back policy manifest rejected.
