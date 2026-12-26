# Implementation Matrix — BackendPlatform (Release 1: `V4.0 + V4.1`)

> **Branch:** `feat/backend-core-platform-v4`  
> **Alembic Head:** `0010_wave5_merge` (single merged head joining 11 branch labels)  
> **Contract Parity:** `85/85` OpenAPI v4.0.0 ops · `43` schemas (`42` `additionalProperties: false` + `StreamTicket`) · `5` `securitySchemes` · `10/10` MCP tools · `34` V4.1 additive HTTP ops · `2` WSS endpoints  
> **Status Legend:** `VERIFIED` = verified locally via automated tests on Windows 11 (`.venv` Python 3.13.3, `aiosqlite` WAL, `InMemoryRedisBackend`, mocked external services). `EXTERNAL_VERIFICATION_REQUIRED` = requires live Docker/PG/Redis/MinIO/ClamAV/`pgBackRest`/official `mcp` wheel/third-party credentials before Go-Live.

---

## 1. Stage Coverage Matrix (`STAGE 00` – `STAGE 24`)

| Stage | Scope | Task(s) | Primary Module / Artifact Paths | Verification Test(s) | Local Status | Live Infra Status |
| --- | --- | --- | --- | --- | --- | --- |
| `STAGE 00` | Workspace bootstrap, `.venv`, lockfile, profile | `T-1.1` | `pyproject.toml`, `requirements.lock`, `.gitignore`, `.dockerignore` | `tests/unit/test_core_foundation.py` | `VERIFIED` | `—` |
| `STAGE 01` | Core foundation, UTC clock, errors, `Request-ID`, config precedence | `T-1.1` | `platform/packages/platform_core/**`, `platform/src/core/**`, `platform/src/configuration/**` | `tests/unit/test_core_foundation.py` | `VERIFIED` | `—` |
| `STAGE 02` | Docker Compose, Nginx, PG/PgBouncer, Redis, monitoring, backup templates | `T-1.4` | `platform/compose*.yaml`, `platform/infrastructure/**`, `.env.example` | `tests/unit/test_infra_templates.py` | `VERIFIED` (static) | `EXTERNAL_VERIFICATION_REQUIRED` |
| `STAGE 03` | 13-element `ModuleManifest` registry, DAG cycle check, feature flags | `T-1.1` | `platform/src/registry/**`, `platform/src/feature_flags/**` | `tests/unit/test_core_foundation.py`, `test_wave3_wiring.py`, `test_wave5_wiring.py` | `VERIFIED` | `—` |
| `STAGE 04` | Async DB engine, multi-branch Alembic, outbox/inbox/idempotency | `T-1.2` | `alembic.ini`, `platform/packages/platform_db/**`, `platform/src/database/**`, `platform/migrations/**` | `tests/integration/test_database.py` | `VERIFIED` (SQLite) | `EXTERNAL_VERIFICATION_REQUIRED` (PG roles/`FOR UPDATE`/`RLS`) |
| `STAGE 05` | Single-owner outer ASGI CORS, headers, `MAX_BODY_BYTES`, CSRF, SSRF, audit, metrics | `T-2.1` | `platform/src/core/main.py`, `platform/src/security/**`, `platform/src/audit/**`, `platform/packages/platform_observability/**` | `tests/security/test_security_cors_csrf.py` | `VERIFIED` | `EXTERNAL_VERIFICATION_REQUIRED` (live Nginx/OTel/Grafana) |
| `STAGE 06` | Identity, Argon2id, OTP, RS256 rotation, web/native/admin sessions, TOTP MFA, RBAC (27 ops) | `T-2.2` | `platform/packages/platform_identity/**`, `platform/packages/platform_access/**`, `platform/src/identity/**`, `platform/src/authorization/**` | `tests/security/test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` | `EXTERNAL_VERIFICATION_REQUIRED` (PG row locks / live Redis) |
| `STAGE 07` | Dual Redis (`cache` `allkeys-lru` vs `control` `noeviction`), ACL namespaces, `503` fail-closed | `T-1.3` | `platform/src/cache/**` | `tests/unit/test_redis_dual.py`, `test_isolation_concurrency.py` | `VERIFIED` (fake) | `EXTERNAL_VERIFICATION_REQUIRED` (live Redis ACL/Lua/AOF) |
| `STAGE 08` | Event bus, transactional outbox relay, inbox dedup, Streams worker, DLQ, lease scheduler | `T-3.1` | `platform/packages/platform_jobs/**`, `platform/src/events/**`, `platform/src/jobs/**`, `platform/src/scheduler/**` | `tests/integration/test_outbox_jobs.py` | `VERIFIED` | `EXTERNAL_VERIFICATION_REQUIRED` (live Streams) |
| `STAGE 09` | Notifications (`SMS.ir`, `SMTP TLS`, budgets, `push` `503` gate, direct OTP port) | `T-3.2` | `platform/packages/platform_notifications/**`, `platform/src/notifications/**` | `tests/integration/test_notifications.py` | `VERIFIED` (mock) | `EXTERNAL_VERIFICATION_REQUIRED` (live SMS.ir/SMTP) |
| `STAGE 10` | Generic billing (`int64` IRR, ZarinPal V4, Zibal, NextPay, reconcile, 2-person MFA refunds) | `T-4.1` | `platform/packages/platform_payments/**`, `platform/src/billing/**` | `tests/integration/test_billing_payments.py`, `test_isolation_concurrency.py` | `VERIFIED` (mock) | `EXTERNAL_VERIFICATION_REQUIRED` (live gateways / PG `FOR UPDATE`) |
| `STAGE 11` | File Manager V4.0 strict (4 ops, 6 tables) + Ch. 17 V4.1a+b (33 additive ops, Local/S3/AV) | `T-3.3a/b/c` | `platform/packages/platform_storage/**`, `platform/src/storage/**` | `tests/integration/test_storage_v4.py`, `test_storage_v41a.py`, `test_storage_v41b.py` | `VERIFIED` (local/mock) | `EXTERNAL_VERIFICATION_REQUIRED` (MinIO/S3, ClamAV, PG `NULLS NOT DISTINCT`) |
| `STAGE 12` | Realtime single-use tickets (`201`) + authenticated WSS, monotonic `seq`, replay, `4408` | `T-3.4` | `platform/src/realtime/**` | `tests/integration/test_realtime_ws.py`, `test_isolation_concurrency.py` | `VERIFIED` | `EXTERNAL_VERIFICATION_REQUIRED` (live Redis Pub/Sub multi-replica) |
| `STAGE 13` | Administration (`13` core ops + storage/billing/bridge/AI admin) & Operations (`5` ops) | `T-2.3`, `T-3.5`, `T-4.1` | `platform/src/administration/**`, `platform/src/monitoring/**` | `tests/integration/test_admin_ops.py`, `test_wave3_wiring.py` | `VERIFIED` | `—` |
| `STAGE 14` | API Bridge (`6` ops, default-deny, one-way MFA grants, 16 KiB single-parse JSON) | `T-5.1` | `platform/src/bridge/**` | `tests/integration/test_bridge.py`, `test_isolation_concurrency.py` | `VERIFIED` | `—` |
| `STAGE 15` | Read-only `/mcp` Streamable HTTP (`10/10` `MCP.json` tools, OAuth 2.1 + PKCE, fresh RAG key) | `T-5.2`, `T-5.5` | `platform/src/mcp/**` | `tests/contracts/test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) | `EXTERNAL_VERIFICATION_REQUIRED` (official `mcp` SDK wheel) |
| `STAGE 16` | Optional AI Gateway (`10` ops, `NUMERIC(18,6)` budget, `503` isolation, RFC 8785 HITL) | `T-5.3` | `platform/src/ai/**`, `platform/src/approvals/**` | `tests/integration/test_ai_gateway.py`, `test_isolation_concurrency.py` | `VERIFIED` (mock) | `EXTERNAL_VERIFICATION_REQUIRED` (live LLM providers) |
| `STAGE 17` | Knowledge / RAG (`3` V4 ops + V4.1+ list, clean gate, Persian norm, lockout-first sync) | `T-5.4` | `platform/src/knowledge/**` | `tests/integration/test_knowledge_rag.py`, `test_wave5_wiring.py` | `VERIFIED` (hash vec) | `EXTERNAL_VERIFICATION_REQUIRED` (live `pgvector` ANN) |
| `STAGE 18` | App observability core + Prometheus/Alertmanager/Grafana/OTel templates | `T-1.4`, `T-2.1`, `T-2.3` | `platform/packages/platform_observability/**`, `platform/infrastructure/monitoring/**` | `tests/security/test_security_cors_csrf.py`, `test_infra_templates.py` | `VERIFIED` (templates) | `EXTERNAL_VERIFICATION_REQUIRED` (live Prometheus/OTel) |
| `STAGE 19` | `pgBackRest` PITR (`archive_timeout=60s`, RPO `<= 5m` / RTO `<= 60m`) + dry-run restore check | `T-1.4`, `T-6.1`, `T-6.3` | `platform/infrastructure/backup/**`, `platform/cli.py` | `tests/unit/test_infra_templates.py`, `test_cli_generator.py`, `test_isolation_concurrency.py` | `VERIFIED` (dry-run) | `EXTERNAL_VERIFICATION_REQUIRED` (live `pgBackRest` PITR drill) |
| `STAGE 20` | CLI (`16` commands incl. `doctor`, `generate-sdk`, `generate-client`, `enroll-admin-mfa`) + app template | `T-6.1` | `platform/cli.py`, `platform/templates/**`, `platform/scripts/**` | `tests/unit/test_cli_generator.py` | `VERIFIED` | `—` |
| `STAGE 21` | Dual OpenAPI exports (V4 strict + V4.1 additive), Postman v2.1, guides, `contract_diff.py` | `T-6.2` | `platform/docs/**` | `tests/contracts/test_openapi_contract_parity.py` | `VERIFIED` | `—` |
| `STAGE 22` | Dual-app isolation, concurrency/chaos races, DR dry-run safety | `T-6.3` | `tests/security/test_isolation_concurrency.py` | `tests/security/test_isolation_concurrency.py` | `VERIFIED` | `EXTERNAL_VERIFICATION_REQUIRED` (PG/Redis live chaos) |
| `STAGE 23` | Load & SLO benchmarks (`10`/`50`/`100 VU`, `70/20/10` mix, WS latency) | `T-6.3` | `tests/performance/test_load_slo.py`, `platform/artifacts/load_benchmark_local_sqlite.json` | `tests/performance/test_load_slo.py` | `VERIFIED` (`LOCAL_SQLITE_ONLY`) | `EXTERNAL_VERIFICATION_REQUIRED` (PG/PgBouncer/Nginx prod load) |
| `STAGE 24` | Final artifact matrix, test results, known issues, decisions, walkthrough, resume | `T-6.3` | `docs/IMPLEMENTATION_MATRIX.md`, `TEST_RESULTS.md`, `KNOWN_ISSUES.md`, `DECISIONS.md`, `WALKTHROUGH.md`, `PROGRESS.md`, `RESUME.md` | Full repo gate (`ruff`, `mypy`, `compileall`, `alembic`, `contract_diff`, `pytest`) | `VERIFIED` | `—` |

---

## 2. Discrepancy Register (`D-01` – `D-14`) & 4 Review Findings

| ID | Summary | Resolution & Enforcement | Status |
| --- | --- | --- | --- |
| `D-01` | 3-way folder layout divergence | `ADR-01`: `platform/packages/*` + `platform/src/*` + `apps/{app_id}` (repo-root config per `SC-17`). | `VERIFIED` |
| `D-02` | V4 minimal 4-op `storage` vs Ch. 17 | Strict V4 sync `200 File` (`<= 25 MiB`, `<= 15s`) + additive V4.1a/b routes (`confirm-async` `202`). | `VERIFIED` |
| `D-03` | `realtime` untagged in V4; billing admin tagged `panel` | Auth by `x-access`/`x-permission`; tagged `realtime` in `openapi_v41_additive.json`. | `VERIFIED` |
| `D-04` | MCP `post_knowledge_search` omits `Idempotency-Key`; `limit=999` | MCP injects fresh UUID4 per call; jobs clamped `<= 100`, RAG excerpts clamped `<= 5`. | `VERIFIED` |
| `D-05` | 42/43 schemas `additionalProperties: false` (`StreamTicket` exception) | Enforced strictly in Pydantic models + `openapi_v4_strict.json` + `contract_diff.py`. | `VERIFIED` |
| `D-06` | AI `task` free string vs registry | 4-value `task` enum enforced in `ai/service.py`; `Prompt Registry` deferred to Wave 7 (`T-7.3a`). | `VERIFIED` (V4) |
| `D-07` | `push` channel without device-token routes | Gated behind `PUSH_ADAPTER_ENABLED=false`, returning deterministic `503 CHANNEL_DISABLED`. | `VERIFIED` |
| `D-08` | Admin MFA enrollment absent from OpenAPI | Out-of-band CLI command `cli.py enroll-admin-mfa` (never returned over HTTP). | `VERIFIED` |
| `D-09` | RPO/RTO conflict (`24h/4h` vs `<=5m / <=60m`) | `ADR-08` (`pgBackRest`, `archive_timeout=60s`); live PITR drill pending staging. | `EXTERNAL_VERIFICATION_REQUIRED` |
| `D-10` | Legacy `REDIS_URL_FILE` / `CORS_ORIGINS` env keys | Mapped with deprecation warning; prod fails fast if ambiguous. | `VERIFIED` |
| `D-11` | Historical chapter gaps in `Foundation.md` / `Clients.md` | Preserved verbatim in mirror docs. | `VERIFIED` |
| `D-12` | Disabled module visibility vs 85-op master contract | Live `/openapi.json` omits disabled modules completely. | `VERIFIED` |
| `D-13` | Optimistic concurrency inconsistency | `flags` preserves `body.version`; `roles` checks `version` internally; V4.1+ uses `If-Match`. | `VERIFIED` |
| `D-14` | `?permanent=true` vs `POST /files/{id}/purge`; `amount >= 0` | `DELETE /files/{id}` strictly soft-delete; purge via `POST /files/{id}/purge`; `amount >= 1` IRR. | `VERIFIED` |
| `RF-1` | File `size >= 1` & upper bound | `UploadRequest.size` enforces `1 <= size <= MAX_FILE_SIZE_BYTES`, rejects `bool`. | `VERIFIED` |
| `RF-2` | PG `NULL != NULL` on `file_folders` | `UNIQUE NULLS NOT DISTINCT` PG DDL + `COALESCE` SQLite fallback; live PG check pending. | `EXTERNAL_VERIFICATION_REQUIRED` |
| `RF-3` | Quota sum for `file_versions` & `MAX_VERSIONS_PER_FILE` | Sums all unpurged versions + enforces `MAX_VERSIONS_PER_FILE` (`test_storage_v41b.py`). | `VERIFIED` |
| `RF-4` | Unbounded `GET /admin/ai/proposals` & `GET /admin/connections` | Active/retention caps enforced in V4; cursor params in V4.1 additive export. | `VERIFIED` |

---

## 3. MCP Read-Only Tool Coverage (`10/10`, `docs/contracts/MCP.json`)

| # | Tool Name (`operationId`) | Scope | Tier | Module File | Test Coverage | Status |
| ---: | --- | --- | --- | --- | --- | --- |
| 1 | `get_config` | `read:get_config` | `public` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 2 | `get_payments_providers` | `read:get_payments_providers` | `public` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 3 | `get_ai_usage` | `read:get_ai_usage` | `user` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 4 | `get_admin_ai_usage` | `read:get_admin_ai_usage` | `admin` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 5 | `get_admin_ops_health` | `read:get_admin_ops_health` | `admin` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 6 | `get_admin_ops_metrics` | `read:get_admin_ops_metrics` | `admin` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 7 | `get_intents_id_status` | `read:get_intents_id_status` | `user` | `platform/src/mcp/dispatcher.py` (strips `redirect_url`) | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 8 | `get_admin_jobs` | `read:get_admin_jobs` | `admin` | `platform/src/mcp/dispatcher.py` (clamps `limit <= 100`) | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 9 | `get_admin_flags` | `read:get_admin_flags` | `admin` | `platform/src/mcp/catalog.py`, `registry/bootstrap.py` | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
| 10 | `post_knowledge_search` | `read:post_knowledge_search` | `user` | `platform/src/mcp/dispatcher.py` (fresh UUID4 key, `limit <= 5`) | `test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |

> Live official `mcp` Python SDK wheel verification (`backend-core-platform[mcp]`) is marked **`EXTERNAL_VERIFICATION_REQUIRED`**.

---

## 4. Full OpenAPI v4.0.0 Operations Matrix (`85/85`)

All 85 operations verified by `platform/docs/contract_diff.py` and `tests/contracts/test_openapi_contract_parity.py`.

### `core` (43 ops)

| # | `operationId` | Method & Path | Code | Implementation File | Verification Test | Status |
| ---: | --- | --- | --- | --- | --- | --- |
| 1 | `get_config` | `GET /api/v1/config` | `200` | `platform/src/core/main.py` | `test_core_foundation.py` | `VERIFIED` |
| 2 | `get_health_live` | `GET /api/v1/health/live` | `200` | `platform/src/core/main.py` | `test_core_foundation.py` | `VERIFIED` |
| 3 | `get_health_ready` | `GET /api/v1/health/ready` | `200` | `platform/src/core/main.py` | `test_core_foundation.py` | `VERIFIED` |
| 4 | `get_me` | `GET /api/v1/me` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 5 | `get_auth_csrf` | `GET /api/v1/auth/csrf` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 6 | `post_auth_register` | `POST /api/v1/auth/register` | `202` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 7 | `post_auth_login` | `POST /api/v1/auth/login` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 8 | `post_auth_refresh` | `POST /api/v1/auth/refresh` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 9 | `post_auth_logout` | `POST /api/v1/auth/logout` | `204` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 10 | `post_auth_logout_all` | `POST /api/v1/auth/logout-all` | `204` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 11 | `post_auth_reauth` | `POST /api/v1/auth/reauth` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 12 | `get_auth_sessions` | `GET /api/v1/auth/sessions` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 13 | `delete_auth_sessions_sid` | `DELETE /api/v1/auth/sessions/{sid}` | `204` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 14 | `post_auth_otp_request` | `POST /api/v1/auth/otp/request` | `202` | `platform/src/identity/router.py` | `test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 15 | `post_auth_otp_verify` | `POST /api/v1/auth/otp/verify` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 16 | `post_auth_otp_reset_proof` | `POST /api/v1/auth/otp/reset-proof` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 17 | `post_auth_email_verify` | `POST /api/v1/auth/email/verify` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 18 | `post_auth_password_forgot` | `POST /api/v1/auth/password/forgot` | `202` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 19 | `post_auth_password_reset` | `POST /api/v1/auth/password/reset` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 20 | `post_auth_password_change` | `POST /api/v1/auth/password/change` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 21 | `post_auth_native_login` | `POST /api/v1/auth/native/login` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 22 | `post_auth_native_otp_verify` | `POST /api/v1/auth/native/otp/verify` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 23 | `post_auth_native_refresh` | `POST /api/v1/auth/native/refresh` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 24 | `post_auth_native_logout` | `POST /api/v1/auth/native/logout` | `204` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 25 | `panel_get_auth_csrf` | `GET /api/v1/admin/auth/csrf` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 26 | `post_admin_auth_login` | `POST /api/v1/admin/auth/login` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 27 | `post_admin_auth_mfa` | `POST /api/v1/admin/auth/mfa` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 28 | `panel_post_auth_refresh` | `POST /api/v1/admin/auth/refresh` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 29 | `panel_post_auth_logout` | `POST /api/v1/admin/auth/logout` | `204` | `platform/src/identity/router.py` | `test_auth_sessions.py` | `VERIFIED` |
| 30 | `get_admin_me` | `GET /api/v1/admin/me` | `200` | `platform/src/identity/router.py` | `test_auth_sessions.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 31 | `get_admin_dashboard` | `GET /api/v1/admin/dashboard` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 32 | `get_admin_users` | `GET /api/v1/admin/users` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 33 | `get_admin_users_id` | `GET /api/v1/admin/users/{id}` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 34 | `post_admin_users_id_status` | `POST /api/v1/admin/users/{id}/status` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 35 | `post_admin_users_id_roles` | `POST /api/v1/admin/users/{id}/roles` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 36 | `post_admin_users_id_revoke` | `POST /api/v1/admin/users/{id}/revoke` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 37 | `get_admin_roles` | `GET /api/v1/admin/roles` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 38 | `post_admin_roles` | `POST /api/v1/admin/roles` | `201` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 39 | `put_admin_roles_id` | `PUT /api/v1/admin/roles/{id}` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` *(V4.1+ hardening note)* | `VERIFIED` |
| 40 | `get_admin_settings` | `GET /api/v1/admin/settings` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 41 | `post_admin_settings_key` | `POST /api/v1/admin/settings/{key}` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 42 | `get_admin_audit` | `GET /api/v1/admin/audit` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 43 | `get_admin_notifications` | `GET /api/v1/admin/notifications` | `200` | `platform/src/administration/router.py` | `test_admin_ops.py`, `test_wave3_wiring.py` | `VERIFIED` |

### `ops` (5), `notifications` (1), `realtime` (2), `storage` V4 (4), `billing` (11), `bridge` (6), `ai` (10), `knowledge` V4 (3)

| # | Module | `operationId` | Method & Path | Code | Implementation File | Verification Test | Status |
| ---: | --- | --- | --- | --- | --- | --- | --- |
| 44 | `ops` | `get_admin_ops_health` | `GET /api/v1/admin/ops/health` | `200` | `platform/src/monitoring/router.py` | `test_admin_ops.py`, `test_wave3_wiring.py` | `VERIFIED` |
| 45 | `ops` | `get_admin_ops_metrics` | `GET /api/v1/admin/ops/metrics` | `200` | `platform/src/monitoring/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 46 | `ops` | `get_admin_jobs` | `GET /api/v1/admin/jobs` | `200` | `platform/src/monitoring/router.py` | `test_admin_ops.py`, `test_wave3_wiring.py` | `VERIFIED` |
| 47 | `ops` | `get_admin_flags` | `GET /api/v1/admin/flags` | `200` | `platform/src/monitoring/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 48 | `ops` | `put_admin_flags_key` | `PUT /api/v1/admin/flags/{key}` | `200` | `platform/src/monitoring/router.py` | `test_admin_ops.py` | `VERIFIED` |
| 49 | `notifications` | `post_internal_notifications` | `POST /api/v1/internal/notifications` | `200` | `platform/src/notifications/router.py` | `test_notifications.py` | `VERIFIED` (mock) |
| 50 | `realtime` | `stream_ticket` | `POST /api/v1/realtime/tickets` | `201` | `platform/src/realtime/router.py` | `test_realtime_ws.py`, `test_load_slo.py` | `VERIFIED` |
| 51 | `realtime` | `admin_stream_ticket` | `POST /api/v1/admin/realtime/tickets` | `201` | `platform/src/realtime/router.py` | `test_realtime_ws.py` | `VERIFIED` |
| 52 | `storage` | `post_files_upload_url` | `POST /api/v1/files/upload-url` | `200` | `platform/src/storage/router_v4.py` | `test_storage_v4.py`, `test_isolation_concurrency.py` | `VERIFIED` (local) |
| 53 | `storage` | `post_files_id_confirm` | `POST /api/v1/files/{id}/confirm` | `200` | `platform/src/storage/router_v4.py` | `test_storage_v4.py`, `test_isolation_concurrency.py` | `VERIFIED` (local) |
| 54 | `storage` | `get_files_id` | `GET /api/v1/files/{id}` | `200` | `platform/src/storage/router_v4.py` | `test_storage_v4.py`, `test_isolation_concurrency.py` | `VERIFIED` (local) |
| 55 | `storage` | `delete_files_id` | `DELETE /api/v1/files/{id}` | `200` | `platform/src/storage/router_v4.py` | `test_storage_v4.py` | `VERIFIED` (local) |
| 56 | `billing` | `get_payments_providers` | `GET /api/v1/payments/providers` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` |
| 57 | `billing` | `get_payments_callback_provider` | `GET /api/v1/payments/callback/{provider}` | `303` | `platform/src/billing/manifest.py` | `test_billing_payments.py`, `test_isolation_concurrency.py` | `VERIFIED` (mock) |
| 58 | `billing` | `post_internal_intents` | `POST /api/v1/internal/intents` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py`, `test_load_slo.py` | `VERIFIED` |
| 59 | `billing` | `post_intents_id_payments` | `POST /api/v1/intents/{id}/payments` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` (mock) |
| 60 | `billing` | `get_intents_id_status` | `GET /api/v1/intents/{id}/status` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py`, `test_load_slo.py` | `VERIFIED` |
| 61 | `billing` | `get_admin_payments` | `GET /api/v1/admin/payments` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` |
| 62 | `billing` | `get_admin_payments_id` | `GET /api/v1/admin/payments/{id}` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` |
| 63 | `billing` | `post_admin_payments_id_reconcile` | `POST /api/v1/admin/payments/{id}/reconcile` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py`, `test_isolation_concurrency.py` | `VERIFIED` (mock) |
| 64 | `billing` | `post_admin_payments_id_refunds` | `POST /api/v1/admin/payments/{id}/refunds` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` (mock) |
| 65 | `billing` | `get_admin_refunds` | `GET /api/v1/admin/refunds` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` |
| 66 | `billing` | `post_admin_refunds_id_decision` | `POST /api/v1/admin/refunds/{id}/decision` | `200` | `platform/src/billing/manifest.py` | `test_billing_payments.py` | `VERIFIED` (mock) |
| 67 | `bridge` | `get_bridge_tools` | `GET /api/v1/bridge/tools` | `200` | `platform/src/bridge/manifest.py` | `test_bridge.py` | `VERIFIED` |
| 68 | `bridge` | `post_bridge_invoke` | `POST /api/v1/bridge/invoke` | `200` | `platform/src/bridge/manifest.py` | `test_bridge.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 69 | `bridge` | `get_admin_connections` | `GET /api/v1/admin/connections` | `200` | `platform/src/bridge/manifest.py` | `test_bridge.py` | `VERIFIED` |
| 70 | `bridge` | `post_admin_connections` | `POST /api/v1/admin/connections` | `200` | `platform/src/bridge/manifest.py` | `test_bridge.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 71 | `bridge` | `post_admin_connections_id_accept` | `POST /api/v1/admin/connections/{id}/accept` | `200` | `platform/src/bridge/manifest.py` | `test_bridge.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| 72 | `bridge` | `delete_admin_connections_id` | `DELETE /api/v1/admin/connections/{id}` | `200` | `platform/src/bridge/manifest.py` | `test_bridge.py` | `VERIFIED` |
| 73 | `ai` | `post_ai_runs` | `POST /api/v1/ai/runs` | `202` | `platform/src/ai/manifest.py` | `test_ai_gateway.py`, `test_isolation_concurrency.py` | `VERIFIED` (mock) |
| 74 | `ai` | `get_ai_runs_id` | `GET /api/v1/ai/runs/{id}` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` (mock) |
| 75 | `ai` | `post_ai_runs_id_cancel` | `POST /api/v1/ai/runs/{id}/cancel` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` (mock) |
| 76 | `ai` | `get_ai_usage` | `GET /api/v1/ai/usage` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` |
| 77 | `ai` | `post_admin_ai_runs` | `POST /api/v1/admin/ai/runs` | `202` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` (mock) |
| 78 | `ai` | `get_admin_ai_runs_id` | `GET /api/v1/admin/ai/runs/{id}` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` (mock) |
| 79 | `ai` | `get_admin_ai_usage` | `GET /api/v1/admin/ai/usage` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` |
| 80 | `ai` | `get_admin_ai_proposals` | `GET /api/v1/admin/ai/proposals` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` |
| 81 | `ai` | `get_admin_ai_proposals_id` | `GET /api/v1/admin/ai/proposals/{id}` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` |
| 82 | `ai` | `post_admin_ai_proposals_id_decision` | `POST /api/v1/admin/ai/proposals/{id}/decision` | `200` | `platform/src/ai/manifest.py` | `test_ai_gateway.py` | `VERIFIED` |
| 83 | `knowledge` | `post_knowledge_documents` | `POST /api/v1/knowledge/documents` | `200` | `platform/src/knowledge/manifest.py` | `test_knowledge_rag.py`, `test_isolation_concurrency.py` | `VERIFIED` (hash vec) |
| 84 | `knowledge` | `delete_knowledge_documents_id` | `DELETE /api/v1/knowledge/documents/{id}` | `200` | `platform/src/knowledge/manifest.py` | `test_knowledge_rag.py`, `test_wave5_wiring.py` | `VERIFIED` |
| 85 | `knowledge` | `post_knowledge_search` | `POST /api/v1/knowledge/search` | `200` | `platform/src/knowledge/manifest.py` | `test_knowledge_rag.py`, `test_wave5_wiring.py` | `VERIFIED` (hash vec) |

---

## 5. V4.1 Additive Routes (Ch. 17 File Manager + `knowledge` List — 34 HTTP + 2 WSS + `/mcp`)

| Group | Count | Routes | Implementation | Test Suite | Status |
| --- | ---: | --- | --- | --- | --- |
| `storage` V4.1a (Files/Folders/Quota/Local) | 12 | `GET /files`, `POST /files/{id}/confirm-async` (`202`), `GET /files/{id}/metadata`, `PATCH /files/{id}`, `POST /files/{id}/download-url`, `GET /files/{id}/content`, `POST /files/local-upload/{token}`, `GET/POST /files/folders`, `PATCH/DELETE /files/folders/{id}`, `GET /files/quota` | `platform/src/storage/router_v41a.py` | `tests/integration/test_storage_v41a.py` | `VERIFIED` (local/mock) |
| `storage` V4.1a (Admin & Internal) | 9 | `GET /admin/files`, `GET /admin/files/quarantine`, `POST /admin/files/{id}/quarantine/decision`, `GET /admin/storage/quotas`, `PUT /admin/storage/quotas/{scope_id}`, `GET /admin/storage/usage`, `POST /internal/files/from-artifact`, `POST /internal/files/{id}/download-url`, `GET /internal/files/{id}/metadata` | `platform/src/storage/router_v41a.py` | `tests/integration/test_storage_v41a.py`, `test_wave3_wiring.py` | `VERIFIED` (local/mock) |
| `storage` V4.1b (Multipart/Versions/Trash/Shares/Preview) | 12 | `POST /files/multipart/initiate`, `POST /files/{id}/multipart/complete`, `DELETE /files/{id}/multipart`, `GET /files/{id}/versions`, `POST /files/{id}/versions/{ver}/restore`, `POST /files/{id}/restore`, `POST /files/{id}/purge`, `GET/POST /files/{id}/shares`, `DELETE /files/{id}/shares/{share_id}`, `GET /files/shares/{token}`, `GET /files/{id}/preview` | `platform/src/storage/router_v41b.py` | `tests/integration/test_storage_v41b.py`, `test_isolation_concurrency.py` | `VERIFIED` (local/mock) |
| `knowledge` V4.1+ | 1 | `GET /knowledge/documents` (keyset cursor page) | `platform/src/knowledge/manifest.py` | `tests/integration/test_knowledge_rag.py` | `VERIFIED` |
| Realtime WSS | 2 | `WSS /api/v1/realtime/ws`, `WSS /api/v1/admin/realtime/ws` | `platform/src/realtime/router.py` | `tests/integration/test_realtime_ws.py`, `test_isolation_concurrency.py` | `VERIFIED` |
| MCP Streamable HTTP | 1 | `POST /mcp` (JSON-RPC 2.0, mounted outside OpenAPI) | `platform/src/mcp/manifest.py` | `tests/contracts/test_mcp_server.py`, `test_wave5_wiring.py` | `VERIFIED` (local) |
