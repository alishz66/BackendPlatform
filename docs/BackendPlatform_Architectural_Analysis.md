# Backend Core Platform — Architectural Analysis & FMEA

> **Status:** Phase 1 Design & Hardening Baseline (Contract-First, pre-implementation)  
> **Repository:** `d:\Projects\personal\BackendPlatform` (`https://github.com/alishz66/BackendPlatform`)  
> **Sources Synthesized:** `docs/Backend_Core_Gemini.md`, `docs/Backend_Core_Codex.md`, `docs/Backend_Core_OpenAPI.json`, `docs/Backend_Core_Platform_V4_FA.zip` (all 12 files), `docs/Backend_Core_Proposal_V4_FA.md` (Ch. 1–17), `docs/Backend_Core_V5_Codex.md`, `docs/Backend_Core_Review_and_V5_Analysis_FA.md`.

---

## 1. Executive Scope & Baseline Inventory

This project delivers a **reusable, business-independent Python Backend Core Platform** capable of booting with zero business modules (`/api/v1/health/live`, `/api/v1/health/ready`, `/api/v1/config`).

### 1.1 Explicit Out-of-Scope (Strict Exclusion)
- The 6 conceptual examples in `appendix/Ideas_FA.md` (خانه‌چین، سایه‌معامله، رادیو نیمه‌شب، کافه لهجه، آزمایشگاه فرضیه، باغبان مدار) are **strictly excluded** from code, migrations, APIs, seeds, and acceptance tests.
- No shopping carts, products, inventory, orders, subscriptions, game currencies, or business workflows.
- No Angular, Flutter, or Admin UI frontends (contracts & integration docs only).
- No permanent demo apps or sample credentials; no live SMS, email, payment, or paid AI calls during dev/test.

### 1.2 Verified Contract Baseline (`docs/Backend_Core_OpenAPI.json` & `contracts/MCP.json`)
- **OpenAPI `3.1.0` / `info.version: "4.0.0"` / server `/api/v1`:** **82 paths**, **85 HTTP operations**, **43 schemas** (42 with `additionalProperties: false`; sole exception: `StreamTicket`), **5 `securitySchemes`** (`access`, `refresh`, `adminRefresh`, `csrf`, `service`).
- **Operations by `x-module` (85 total):** `core` (43), `billing` (11), `ai` (10), `bridge` (6), `ops` (5), `storage` (4), `knowledge` (3), `realtime` (2 — untagged in OpenAPI), `notifications` (1).
- **Operations by `x-access` (85 total):** `admin` (35, all with `x-permission == operationId`), `user` (20), `public` (19), `cookie` (4), `service` (4), `read` (2), `admin-session` (1: `get_admin_me`).
- **Schemas by Domain (43 total):** Shared (5: `Error`, `FieldError`, `Ok`, `Notice`, `NoticePage`), `core` (16), `billing` (6), `ops` (5), `ai` (3), `bridge` (3), `storage` (2: `File`, `Upload`), `knowledge` (2: `Answer`, `Document`), `realtime` (1: `StreamTicket`).
- **Header Requirements:** `Idempotency-Key` required on **25** operations (`core` 5, `billing` 5, `ai` 4, `bridge` 3, `storage` 3, `knowledge` 3, `ops` 1, `notifications` 1). `If-Match` required on **1** operation (`POST /admin/settings/{key}`).
- **MCP Server (`contracts/MCP.json`):** **10 read-only tools** matching valid OpenAPI `operationId`s (`get_config`, `get_payments_providers`, `get_ai_usage`, `get_admin_ai_usage`, `get_admin_ops_health`, `get_admin_ops_metrics`, `get_intents_id_status`, `get_admin_jobs`, `get_admin_flags`, `post_knowledge_search`).

---

## 2. Canonical Hybrid Architecture (`ADR-01` – `ADR-08`)

| ADR | Decision | Architectural Rationale & Hard Invariants |
|---|---|---|
| `ADR-01` | **Hybrid Layout:** `platform/packages/*` + `platform/src/*` + `apps/{app_id}` | Resolves 3-way layout divergence (`Foundation.md`, `Implementation.md`, `Gemini.md`). Shared libs have zero network/business deps; `platform/src/` runs modular monolith; `apps/{app_id}` isolates product manifests & Alembic history. |
| `ADR-02` | **Dual Redis:** `REDIS_CACHE_URL_FILE` (`allkeys-lru`) vs `REDIS_CONTROL_URL_FILE` (`noeviction` + AOF) | Prevents cache eviction from wiping OTPs, rate-limit counters, WS tickets, or Streams. Per-app ACL prefixes (`{env}:{app_id}:v4:*`); DB index is NOT a security boundary. |
| `ADR-03` | **Single-Owner CORS:** Outer ASGI middleware (or Edge only) | Eliminates duplicate `Access-Control-Allow-Origin` headers. Separate `WEB_ORIGINS`, `ADMIN_ORIGINS`, `WS_ALLOWED_ORIGINS`, `STORAGE_CORS`. Exact match only (no wildcard/reflection). Covers `OPTIONS` preflight AND `4xx`/`5xx` error responses. |
| `ADR-04` | **Integer IRR Storage:** All internal amounts stored as `int64` IRR | Currency conversion to `IRT` happens **solely** inside `NextPay` adapter (reject non-divisible-by-10 amounts; never round). Never trust client amounts or callbacks as proof of payment. |
| `ADR-05` | **Outbox + Inbox + Streams + Pub/Sub Fan-Out** | Domain mutation and `outbox` insert commit in one DB transaction. Consumers deduplicate via `UNIQUE(consumer_name, event_id)` in `inbox`. Redis Pub/Sub fans out realtime events across API replicas; gaps trigger `sync_required` + REST snapshot. |
| `ADR-06` | **Dual `StorageAdapter` + Presigned Data Plane** | `LocalFilesystemAdapter` (dev/single-node, `X-Accel-Redirect`, HMAC token covering `file_id, version_id, object_key, mode, disposition, max_bytes, exp`) & `S3CompatibleAdapter` (SigV4 locked `Content-Length` + `Content-Type`, Multipart `>= 5 MiB`). FastAPI stays Control Plane only (`MAX_BODY_BYTES=1MB`). Mandatory AV quarantine before any download or RAG ingestion. |
| `ADR-07` | **Read-Only `/mcp` Streamable HTTP** | Uses official MCP SDK + OAuth 2.1/PKCE + `read:{operationId}` scope + `Origin` check. Adapter injects `Idempotency-Key` internally for `post_knowledge_search`. Zero SQL/shell/raw-file/mutating tools. |
| `ADR-08` | **PITR DR (`pgBackRest`, RPO <= 5m / RTO <= 60m)** | Supersedes `Foundation.md` §10 (`24h/4h`) before live payments. Base weekly + diff daily + WAL `archive_timeout=60s` + encrypted 3-2-1 backup. Per-app isolated restore + gateway reconciliation + Redis namespace bump + storage grace period / quota recompute. |

### 2.1 13-Element Module Manifest Contract & Registry Invariants
Every module under `platform/src/registry/` registers a typed manifest containing:
1. `module_id` (matching `x-module`), 2. `version` (semver), 3. `dependencies`, 4. `config_schema` (Pydantic Settings), 5. `routers`, 6. `permissions` (`x-permission`), 7. `migrations`, 8. `events_published`, 9. `events_subscribed`, 10. `health_checks`, 11. `lifecycle_hooks` (`on_startup`/`on_shutdown`), 12. `tests`, 13. `docs`.

- **DAG Cycle Check:** Topological sort on startup rejects cycles or missing dependencies with `StartupError`.
- **Disabled Module Rule:** Zero exposed routes (omitted from live `/openapi.json`), zero workers/jobs, zero required secrets.
- **Non-Destructive Disablement:** Flipping a flag/module off never drops tables or deletes financial/file data.

### 2.2 Storage / File Manager V4 + V4.1+ Architecture (6 Tables)
`file_folders`, `files`, `file_versions`, `file_shares`, `storage_quotas`, `file_derivatives` (all inside each product's isolated DB).
- **Backward Compatibility:** All 4 V4 `storage` endpoints preserve exact `Upload`/`File`/`Ok` schemas (`additionalProperties: false`). In strict V4 mode, `post_files_id_confirm` performs synchronous AV check and returns `200 File` only when `scan_state == "clean"`. Async `202` + rich `FileMetadata`, folders, multipart, versioning, shares, quotas, trash/restore/purge, derivatives, `/admin/files*`, `/admin/storage/*`, and `/internal/files/*` ship strictly as additive V4.1+ routes.
- **Hardened File Security:** `Content-Disposition` sanitized per RFC 5987, `X-Content-Type-Options: nosniff`, mandatory `Content-Security-Policy: sandbox` on same-origin `inline` streaming, `HTTP Range` (`206`), `SELECT ... FOR UPDATE` across `multipart/complete`, `multipart/abort`, and `Orphan GC`.

---

## 3. Discrepancy Register (`D-01` – `D-14`) & 6 Review Findings

| ID | Severity | Finding | Resolution Enforced in Master Roadmap |
|---|---|---|---|
| `D-01` | MAJOR | 3-way folder layout divergence (`Foundation.md`, `Implementation.md`, `Gemini.md`) | `ADR-01`: `platform/packages/*` + `platform/src/*` + `apps/{app_id}` (`T-1.1`). |
| `D-02` | MAJOR | V4 `storage` has only 4 minimal ops (`sync 200 File`) vs `STAGE 11/13/17` | Preserve V4 strict sync `clean` gate; ship Ch. 17 V4.1+ additive API (`T-3.3`). |
| `D-03` | MODERATE | `realtime` ops untagged; admin billing tagged `panel` | Authorize/register by `x-module` & `x-permission`; tag in V4.1 export (`T-1.1`, `T-6.2`). |
| `D-04` | MAJOR | `post_knowledge_search` omits `Idempotency-Key` in `MCP.json`; `limit` max `999` vs `100`/`5` | MCP adapter injects internal key (`T-5.2`); service clamps `limit` (`<= 100` jobs, `<= 5` RAG excerpts). |
| `D-05` | MAJOR | 42/43 schemas enforce `additionalProperties: false` (`StreamTicket` exception) | Zero extra fields on V4 `Upload`/`File`; use new V4.1+ schemas (`FileMetadata`, etc.) (`T-3.3`). |
| `D-06` | MODERATE | `STAGE 16` requires model registry/prompts/health; OpenAPI `task` is free `string` | Enforce 4-value `task` enum in service (`T-5.3`); ship `Prompt Registry` in V5.0 (`T-7.3a`). |
| `D-07` | MODERATE | `POST /internal/notifications` allows `push` without device-token routes | Gate behind `PUSH_ADAPTER_ENABLED=false` returning explicit error (`T-3.2`). |
| `D-08` | MODERATE | Admin MFA enrollment/recovery routes absent from OpenAPI | Handle via CLI/out-of-band command in V4 (`T-2.2`, `T-6.1`). |
| `D-09` | MAJOR | RPO/RTO conflict (`24h/4h` vs `<= 5m / <= 60m`) | `Operations.md` wins (`ADR-08`): `pgBackRest` + `archive_timeout=60s` (`T-1.4`, `T-6.1`). |
| `D-10` | MODERATE | Legacy `REDIS_URL_FILE`/`CORS_ORIGINS` vs split V4 keys | Map & emit deprecation warning; fail prod if ambiguous (`T-1.1`). |
| `D-11` | INFO | Historical chapter numbering gaps in `Foundation.md` & `Clients.md` | Preserved verbatim per `README_FA.md`; new analysis in Ch. 16–17. |
| `D-12` | MODERATE | `admin.{domain}` routing & disabled module visibility vs 85-op master contract | Live `/openapi.json` & Nginx expose only enabled/allowed routes (`T-1.1`, `T-1.4`, `T-2.3`). |
| **`D-13` (New)** | **MAJOR** | Optimistic concurrency inconsistency: only `POST /admin/settings/{key}` uses `If-Match`; `PUT /admin/flags/{key}` uses `body.version`; `PUT /admin/roles/{id}` has neither | Preserve `flags` V4 compat; enforce `version` check on `roles` internally; standardize `If-Match` on all V4.1+ mutating endpoints (`T-2.3`, `T-3.3`, `T-6.2`). |
| **`D-14` (New)** | **MODERATE** | Parallel `?permanent=true` on `DELETE /files/{id}` + `POST /files/{id}/purge`; OpenAPI `Intent.amount` allows `minimum: 0` | Keep V4 `DELETE /files/{id}` strictly soft-delete (no `?permanent=true`); purge only via `POST /files/{id}/purge` (`T-3.3`). Enforce `amount > 0` + provider minimum in billing service (`T-4.1`). |

### Additional 4 Review Findings (Mandatory in `T-3.3`, `T-5.1`, `T-5.3`, `T-6.2`)
1. **MAJOR — File `size >= 1` & upper bound:** OpenAPI `size` is unconstrained `integer`. Validate `1 <= size <= MAX_FILE_SIZE_BYTES` on upload-url and multipart initiate so negative sizes cannot bypass `used_bytes + reserved_bytes + size <= hard_limit_bytes`.
2. **MAJOR — PostgreSQL `NULL != NULL` on `file_folders`:** Unique constraint `(owner_id, parent_id, lower(name)) WHERE deleted_at IS NULL` permits duplicate root/system folders in PG. Use `UNIQUE NULLS NOT DISTINCT` (PG 15+) or `COALESCE` functional unique index (`T-3.3`).
3. **MAJOR — Quota accounting for `file_versions` & `file_derivatives`:** Define `used_bytes` as sum of ALL non-purged `file_versions` (plus heavy derivatives per policy) and enforce `MAX_VERSIONS_PER_FILE` (`T-3.3`).
4. **MODERATE — Unbounded arrays on `GET /admin/ai/proposals` & `GET /admin/connections`:** Add retention/active filter caps in V4 (`T-5.1`, `T-5.3`) and cursor pagination in V4.1+ (`T-6.2`).

---

## 4. Failure Mode & Effects Analysis (FMEA)

| Area | Failure Mode & Trigger | Severity | Detection | Concrete Mitigation & Executable Verification |
|---|---|---|---|---|
| **Auth / Concurrency** | Refresh token reuse or concurrent refresh storm across 2 tabs | CRITICAL | `REFRESH_REUSED` alert + audit row | `SELECT ... FOR UPDATE` row lock; reuse **commits full family revocation first**, then returns `401`. Tested via concurrent `asyncio.gather` race (`T-2.2`, `T-6.3`). |
| **Auth / OTP** | Parallel OTP verify attempts brute-forcing 6-digit code | CRITICAL | High failed verify rate | Atomic single-consume counter in Redis Control (`noeviction`); constant-time HMAC compare; increment attempts even on error; `503` if Redis Control down (`T-1.3`, `T-2.2`). |
| **Payments** | Duplicate callback / callback vs reconcile race / NextPay 10m expiry | CRITICAL | Pending > 2m alert, amount mismatch | `UNIQUE(provider, merchant_alias, provider_token)`, max 1 open attempt per intent, never downgrade `paid`, verify strictly from DB amount, reconcile job every 60s, NextPay 10m verify / 20m refund guard (`T-4.1`). |
| **Payments / Quota** | Negative or `0` IRR `Intent.amount` / non-divisible NextPay amount | HIGH | `422 VALIDATION_ERROR` | Reject `amount <= 0` (`D-14`) and reject `amount % 10 != 0` inside NextPay adapter without rounding (`T-4.1`). |
| **Storage / Concurrency** | `multipart/complete` vs `abort` vs `Orphan GC` double-free of `reserved_bytes` | CRITICAL | `reserved_bytes < 0` or quota drift | Conditional atomic quota reserve + `SELECT ... FOR UPDATE` across complete/abort/GC + `ListParts` server-side byte-sum check + `422` & immediate purge on size mismatch (`T-3.3`). |
| **Storage / Security** | Malicious upload, `inline` XSS, path traversal, or `file_versions` quota bypass | CRITICAL | AV quarantine count / `423` blocked | UUID object key + `Path.resolve()` prefix check + Magic Bytes + ClamAV quarantine (`scan_state != clean` blocks download & RAG) + `CSP: sandbox` on `inline` + sum all unpurged versions (`T-3.3`). |
| **Outbox / Workers** | Worker crash after DB commit before ACK / Redis restart | HIGH | `oldest outbox > 60s` alert | Domain write + `outbox` in one TX; ACK only after commit; consumer `inbox` `UNIQUE(consumer_name, event_id)`; scheduler `lease_until` + exponential backoff + DLQ (`T-3.1`). |
| **Idempotency** | Client retries timed-out write with same key but altered payload | HIGH | `409 IDEMPOTENCY_CONFLICT` | Persistent `idempotency_keys` keyed by `(principal, op, key)` + canonical `body_hash`; check replay before version check (`T-1.2`, `T-2.3`, `T-4.1`). |
| **CORS / Isolation** | Missing CORS on `4xx`/`5xx`, duplicate Nginx/ASGI headers, cross-app JWT/DB access | CRITICAL | Browser/HTTP matrix tests | Single-owner outer ASGI CORS covering all errors (`ADR-03`); `REVOKE CONNECT` + distinct `aud` (`{app_id}-admin` vs client) + per-app Redis ACL (`T-1.4`, `T-2.1`, `T-2.2`, `T-6.3`). |
| **PITR / DR** | Restore rolls DB to `T0` leaving orphaned/purged S3 objects and drifted quotas | HIGH | Post-restore checksum mismatch | Storage grace period / S3 Versioning > PITR window; post-PITR `storage-reconcile` recomputes `storage_quotas`, invalidates Redis OTP/sessions, pauses delivery until gateway receipt reconciliation (`T-1.4`, `T-3.3`, `T-6.1`). |
| **AI / RAG / MCP** | Indirect prompt injection, ACL leak in RAG, `503` cascade, `Semantic Cache` leak | CRITICAL | Eval suite (zero-leak / zero-ungrounded gate) | Pre + Post SQL ACL filtering, Read-ACL Lockout on `file.deleted`/`quarantined`, sandboxed text extraction, untrusted data delimiters, `503 AI_UNAVAILABLE` isolation, HITL `digest` + MFA; `Semantic Cache` deferred to V5.1 strictly scoped to `(app_id, tenant_id, acl_hash, prompt_version, public_only)` (`T-5.2`..`T-5.4`, `T-8.3`). |
| **V5 Blast Radius** | Control Plane compromise cascading to all apps / Multi-Tenancy merging app DBs | CRITICAL | mTLS / policy signature check | Multi-Tenancy strictly **intra-app B2B RLS** inside each product DB (`T-7.2`); Control Plane strictly **read-only telemetry + pull-based signed policy** (`T-8.2`). |

---

## 5. Windows 11 Local Toolchain & Verification Strategy

Because `docker` and `uv` are not currently installed in the host `PATH` (while `py -3` Python `3.13.3`, `pip`, `git`, `node`/`npm`, `redis-cli` ARE available):
1. **Local Execution (`.venv`):** Use `py -3 -m venv .venv` and install pinned dependencies into `.venv`. Never invoke `python` directly (`C:\Python27\python.exe`).
2. **Dual-Mode Adapters:** Production code ships full async PostgreSQL (`asyncpg`, `pgvector`, `RLS`, `SELECT ... FOR UPDATE`, `UNIQUE NULLS NOT DISTINCT`), `redis.asyncio`, `S3CompatibleAdapter`, `ClamAV`, `SMS.ir`, `SMTP`, `ZarinPal`/`Zibal`/`NextPay`, and AI adapters. Test suites run against real async SQLite + protocol-faithful in-memory Redis/S3/AV/provider mocks.
3. **Production Infrastructure Artifacts:** Complete `Docker Compose` (`dev`/`test`/`prod`, lightweight & full), `PgBouncer`, `Nginx`, `Prometheus`/`Grafana`/`Alertmanager`/`OTel`, and `pgBackRest` configs are generated and statically validated (`T-1.4`).
4. **Honest Status Labeling:** Requirements requiring live Docker PG/Redis/pgBackRest/S3/ClamAV or real third-party credentials are marked `EXTERNAL_VERIFICATION_REQUIRED` in `docs/IMPLEMENTATION_MATRIX.md` — zero unmeasured claims.

---

## 6. Hardened Technical Invariants Addendum (`spec-challenger` Round 1 Fixes `SC-01` – `SC-22`)

1. **`ADR-01` Repo-Root Path Addendum (`SC-17`):** `pyproject.toml`, `requirements.lock`, `alembic.ini`, `.gitignore`, `.dockerignore`, `.env.example`, and `tests/` live at **repo root** (matching `.agents/project-profile.md`), while runtime packages/source/infra/compose live under `platform/`. When invoking `platform/compose.yaml`, pass `--env-file ../.env` (or maintain `platform/.env.example` symlink/copy). This explicitly supersedes `Gemini.md` §06 placing `pyproject.toml`/`tests/` under `platform/`.
2. **Alembic Multi-Branch & Merge Discipline (`SC-01`):** `alembic.ini` configures `version_locations` / dynamic recursive discovery in `platform/migrations/env.py` across all module subdirs (`core`, `audit`, `identity`, `admin`, `jobs`, `notifications`, `storage`, `billing`, `bridge`, `ai`, `knowledge`, `webhooks`, `tenancy`, `ai_gov`, `v5_sec`, `workflows`, `ai_agents`, `merges`). Each parallel module migration assigns a distinct `branch_labels` and branches off the previous checkpoint head; sequential checkpoints (`T-3.5`, `T-5.5`, `T-7.4`, `T-8.4`) MUST generate an Alembic merge revision and assert `alembic heads` returns **exactly 1 head**.
3. **Artifact Source-of-Truth (`SC-17`):** Maintain `docs/IMPLEMENTATION_MATRIX.md` + `docs/RESUME.md` as authoritative status records updated at every wave checkpoint, alongside `docs/PROGRESS.md`, `docs/TEST_RESULTS.md`, `docs/KNOWN_ISSUES.md`, `docs/DECISIONS.md`, and `docs/WALKTHROUGH.md`.
4. **Mirror Preservation & Superseded Ch. 17 Note (`SC-03`, `SC-22`):** `docs/Backend_Core_Proposal_V4_FA.md` remains byte-identical to `Foundation.md` inside `Backend_Core_Platform_V4_FA.zip` (zero edits to unpacked mirror). Accordingly, Ch. 17.3 Table 1's mention of `?permanent=true` on `DELETE /files/{id}` is formally **superseded by `D-14`** (V4 `DELETE /files/{id}` is soft-delete only; purge is exclusively `POST /files/{id}/purge` in V4.1+). `contracts/MCP.json` is extracted to `docs/contracts/MCP.json` for direct raw JSON parity testing (`SC-22`).
5. **Exact Non-Standard OpenAPI Identifiers & Codes (`SC-08`, `SC-09`):**
   - Admin auth `operationId`s: `panel_get_auth_csrf`, `panel_post_auth_refresh`, `panel_post_auth_logout`.
   - Non-`200` status codes: `201` (`stream_ticket`, `admin_stream_ticket`, `post_admin_roles`), `202` (`post_auth_otp_request`, `post_ai_runs`, `post_admin_ai_runs`), `204` (`post_auth_native_logout`), `303` (`get_payments_callback_provider`).
   - **6 MFA-gated mutating admin ops** requiring body TOTP `code` + RFC 6238 time-step anti-replay in Redis Control: `post_admin_users_id_roles`, `post_admin_settings_key`, `post_admin_payments_id_refunds`, `post_admin_refunds_id_decision`, `post_admin_connections_id_accept`, `post_admin_ai_proposals_id_decision`.
   - Strong `ETag: "{version}"` on `GET /admin/roles` & `GET /admin/settings` (`428` missing / `412` stale on `If-Match`); editable-settings allowlist bans overriding secrets/`DEBUG`. Note `put_admin_roles_id` lacks `If-Match`/`Idempotency-Key`/`code` in V4.0 (queued for V4.1+ hardening).
6. **Hardened Concurrency & Security Invariants (`SC-02`–`SC-05`, `SC-10`–`SC-14`, `SC-18`–`SC-20`):**
   - **Idempotency (`SC-12`):** Simultaneous in-flight duplicate inserts an `in_progress` row and returns `409 IDEMPOTENCY_IN_PROGRESS`; check idempotency replay **before** `If-Match`/version check.
   - **RAG Lockout (`SC-02`):** MCP `post_knowledge_search` injects a **fresh per-request UUID** `Idempotency-Key` (never deterministic!); RAG search responses are excluded from replayable `idempotency_keys` (or purged on ACL change). `T-5.4` subscribes to `file.deleted`, `file.quarantined`, `file.versioned`, and `file.share.*`.
   - **Storage (`SC-03`):** Canonical lock order **`files` → `storage_quotas`** prevents PG deadlocks; ClamAV I/O runs outside open DB transactions; `POST /files/local-upload/{token}` included in `T-3.3`; quarantine `release` requires fresh re-scan pass.
   - **Payments (`SC-11`):** Cap `amount`/`refunded <= 9007199254740991` (`2^53-1`); `FOR UPDATE` on `payment` row summing `requested|approved|submitted|unknown|completed` refunds `<= paid`; ban blind retry on `unknown` refund; enforce `intent.subject == user_id`; strip provider callback params (`Authority`, `trackId`, `trans_id`, `amount`) from `303` URL & logs; store circuit-breaker counters in Redis Control (fallback in-process with warning on outage).
   - **AI/Bridge/Realtime (`SC-12`, `SC-13`):** Single-statement SQL conditional budget reserve; `FOR UPDATE` on run `cancel` vs finish; `NUMERIC(18,6)` / micro-USD cost (never `float`); RFC 8785 canonical HITL `digest` + `pending`/`expires_at` + `requester != approver`; `json.loads(..., object_pairs_hook=...)` duplicate-key rejection + `source != target` + hide `Grant.version` from V4 JSON; WS ticket bound to `(principal_id, session_id, audience)` + persisted/epoch monotonic `seq` + `control.session_revoked` Pub/Sub + close codes `4401`/`4403`/`4408`.
   - **Dual-Dialect SQLite Parity (`SC-10`):** `render_as_batch=True`, UTC-enforcing `TIMESTAMPTZ` `TypeDecorator`, `WAL` + `busy_timeout`; `aiosqlite` cannot prove PG MVCC, `RLS`, `pgvector`, or `SELECT ... FOR UPDATE` (`EXTERNAL_VERIFICATION_REQUIRED`).
   - **V5.0/V5.1 Security (`SC-04`, `SC-05`, `SC-14`, `SC-20`):** `FORCE ROW LEVEL SECURITY` + fail-closed `NULLIF(current_setting('app.current_tenant_id', true), '')::uuid` + expand-contract `tenant_id` backfill + tenant-scoped uniques + allowlisted `PLUGINS_ENABLED`; `audit_chain_head` `FOR UPDATE` lock preventing SHA-256 chain fork; connect-time IP-pinned webhook SSRF guard (`follow_redirects=False`, RFC1918/IPv6-mapped block, `X-Webhook-Timestamp`/`Id`); workflow recursion/depth/fanout caps + `all`/`any` join + per-step idempotency + failed-compensation DLQ; asymmetric `Ed25519`/`RS256` signed Control Plane policies + monotonic `policy_version` anti-rollback + `expires_at`; default-deny `public_only` Semantic Cache + `source_doc_ids`/`knowledge_epoch` invalidation + non-null single-tenant sentinel; Iranian PII regex+checksum (`کد ملی`, `+989`/Persian mobile, 26-char `IR` Sheba, 16-digit Luhn, JWT/API keys); `AES-256-GCM` envelope DEK/KEK + `key_id`; Kill Switch `<= 2s` Pub/Sub fail-closed propagation.
   - **Deferred to V4.1+/V5.0 (`SC-21`):** `GET /ai/runs`, `POST /admin/ai/runs/{id}/cancel`, structured citation fields on `Answer`, `outputSchema` in `MCP.json`, and `put_admin_roles_id` MFA/Idempotency hardening are intentionally deferred out of V4.0 strict scope.
   - **MCP SDK & CLI (`SC-19`):** Official `mcp` SDK pinned in `pyproject.toml` `[mcp]` extra (no divergent custom prod fallback); `generate-client` is a thin alias over `generate-sdk`.
   - **Approved HITL Gate Decisions (Locked):**
     1. **Execution Scope:** Release 1 (`Waves 1–6`: V4.0 Core + V4.1 File Manager + 6 Review Fixes + V5 High-ROI Tooling); Release 2 & 3 (`Waves 7–8`) deferred.
     2. **Local Runtime & Go-Live Gate:** Python 3.13 `.venv` + `pip` dual-mode SQLite/in-memory/mock adapters for Milestone 1 (`EXTERNAL_VERIFICATION_REQUIRED` logged explicitly); live Docker PG (`RLS`, `FOR UPDATE`, `NULLS NOT DISTINCT`, `pgvector`), Redis ACL, ClamAV/MinIO, and `pgBackRest` PITR remain hard Go-Live blockers.
     3. **File Manager Split & Sync/Async AV Switch:** Split `T-3.3` into `T-3.3a`/`T-3.3b`/`T-3.3c`; cap V4 sync `POST /files/{id}/confirm` at `SYNC_AV_MAX_BYTES=26214400` / `SYNC_AV_TIMEOUT_SEC=15`, exposing async `202` via distinct additive `POST /files/{id}/confirm-async`.
     4. **Late Verified Payments & NextPay `>20m` Refunds:** Accept late verified payments as `paid` + emit `payment.late_paid`; route NextPay refunds older than `20m` to `manual_required` Finance ops queue.
     5. **Git Branching:** Feature branch `feat/backend-core-platform-v4` with atomic local commits per task (push only when requested).
