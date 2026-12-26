# Architecture Decision Records & Locked Decisions — BackendPlatform

> **Release:** Release 1 (`V4.0 Core + V4.1 File Manager + V5 High-ROI Tooling`)  
> **Branch:** `feat/backend-core-platform-v4`  
> **Source of Truth:** [BackendPlatform_Architectural_Analysis.md](BackendPlatform_Architectural_Analysis.md)

---

## 1. Canonical Architectural Decisions (`ADR-01` – `ADR-08`)

| ADR | Title | Decision | Hard Invariants & Implementation |
| --- | --- | --- | --- |
| `ADR-01` | **Hybrid Monorepo Layout** | `platform/packages/*` (zero network/business deps) + `platform/src/*` (modular monolith) + `apps/{app_id}` (isolated product manifests & migrations). Repo-root hosts `pyproject.toml`, `requirements.lock`, `alembic.ini`, `.env.example`, and `tests/` (`SC-17`). | Resolves 3-way layout divergence (`D-01`). `cli.py` adds `platform/src` and `platform/packages` to `sys.path` without shadowing stdlib `platform`. |
| `ADR-02` | **Dual Redis Instances** | Separate `REDIS_CACHE_URL_FILE` (`allkeys-lru`, degradable) and `REDIS_CONTROL_URL_FILE` (`noeviction` + AOF, fail-closed `503`). | Per-app ACL prefix `{env}:{app_id}:v4:*`; Redis DB index is NOT a security boundary. Prevents cache eviction from wiping OTPs, rate-limit counters, WS tickets, or Streams. |
| `ADR-03` | **Single-Owner CORS** | Outer ASGI CORS middleware owns all CORS headers (or Edge only — never both). | Separate `WEB_ORIGINS`, `ADMIN_ORIGINS`, `WS_ALLOWED_ORIGINS`, `STORAGE_CORS`. Exact-match allowlist only (no `*`, no reflection, no `null`). Covers `OPTIONS` preflight and ALL `4xx`/`5xx` error responses. `cli.py doctor` scans Nginx templates for duplicate `Access-Control-Allow-*` headers. |
| `ADR-04` | **Integer IRR Storage** | All monetary amounts stored and transmitted internally as `int64` IRR (`1 <= amount <= 9007199254740991`, `2^53 - 1`). | `IRR -> IRT` conversion occurs **solely** inside `NextPayAdapter` and rejects values not divisible by 10 without rounding (`D-14`, `SC-11`). Callbacks NEVER mark a payment `paid` without server-side verification against DB amount. |
| `ADR-05` | **Outbox + Inbox + Streams + Pub/Sub** | Domain mutations and `outbox` rows commit in a single DB transaction. Relay publishes to Redis Streams (`jobs:core`, `jobs:storage_scan`, `jobs:storage_derivatives`); consumers deduplicate via `UNIQUE(consumer_name, event_id)` in `inbox`. | ACK occurs only after consumer commit. Distributed scheduler uses DB `lease_until`. Realtime Pub/Sub fans out events across API replicas; gaps emit `sync_required` (`4408`). |
| `ADR-06` | **Dual `StorageAdapter` + Control-Plane Split** | `LocalFilesystemAdapter` (dev/single-node, HMAC token, `Path.resolve()` traversal guard, `X-Accel-Redirect`) and `S3CompatibleAdapter` (SigV4 locked `Content-Length`/`Content-Type`, Multipart `>= 5 MiB`). | FastAPI enforces `MAX_BODY_BYTES=1MB` except dedicated upload route. Mandatory AV quarantine (`scan_state != "clean"` blocks download & RAG ingestion). Canonical lock order `files` → `storage_quotas`. |
| `ADR-07` | **Read-Only `/mcp` Streamable HTTP** | `/mcp` exposes strictly the 10 read-only tools from `docs/contracts/MCP.json` with OAuth 2.1 + PKCE + `Origin` check + `read:{operationId}` scope + matching principal tier. | Official `mcp` SDK pinned in `[mcp]` extra (`SC-19`; offline wheel verification tracked as `EXTERNAL_VERIFICATION_REQUIRED`). Hard bans on SQL, shell, raw credentials, unrestricted file access, and mutating ops. |
| `ADR-08` | **PITR Disaster Recovery (`pgBackRest`)** | Weekly full + daily differential + continuous WAL (`archive_timeout=60s`) + encrypted 3-2-1 retention targeting `RPO <= 5m`, `RTO <= 60m`. | Supersedes `Foundation.md` §10 (`24h/4h`, `D-09`). `cli.py restore-check --dry-run` verifies manifests non-destructively and refuses live DB paths. Post-PITR flow runs gateway reconciliation + Redis namespace bump + `storage-reconcile`. |

---

## 2. Five Locked HITL Decisions

1. **Execution Scope (Release 1):** Ship Waves 1–6 (`V4.0 Core` + `V4.1 File Manager` + 6 Review Fixes + V5 high-ROI tooling: `PgBouncer`, `CLI doctor`, SDK generator, contract diff). Defer Release 2 (`Wave 7 / V5.0`) and Release 3 (`Wave 8 / V5.1`) until post-V4 stability.
2. **Local Runtime & Go-Live Gate:** Develop and execute Milestone 1 locally on Windows 11 with Python 3.13.3 `.venv` + dual-mode adapters (`aiosqlite` WAL, `InMemoryRedisBackend`, mocked SMS.ir/SMTP/ZarinPal/Zibal/NextPay/S3/ClamAV/AI). Keep live Docker PostgreSQL (`pgvector`, `RLS`, `FOR UPDATE`, `NULLS NOT DISTINCT`), Redis ACL/Lua, ClamAV/MinIO, `pgBackRest` PITR, official `mcp` SDK wheel, and real external providers marked **`EXTERNAL_VERIFICATION_REQUIRED`** as hard Go-Live blockers.
3. **File Manager Split & Sync/Async AV Boundary:** Split `T-3.3` into `T-3.3a` (V4.0 strict 4 ops + 6 tables), `T-3.3b` (V4.1a additive async `202` + metadata/folders/quotas/admin/internal), and `T-3.3c` (V4.1b multipart/versions/trash/purge/shares/derivatives/manifest). Cap V4 strict sync `POST /files/{id}/confirm` at `SYNC_AV_MAX_BYTES=26214400` (25 MiB) / `SYNC_AV_TIMEOUT_SEC=15`, exposing async `202` exclusively on additive `POST /files/{id}/confirm-async`.
4. **Late Verified Payments & NextPay `>20m` Refunds:** Accept verified payments arriving after `intent.expires_at` as `paid` and emit **`payment.late_paid`** to outbox for product reconciliation (never drop silently or auto-refund). Route NextPay refunds older than `20m` to **`manual_required`** Finance operations queue (never blind-retry `unknown` refunds).
5. **Git Branching:** Execute all Release 1 work on branch `feat/backend-core-platform-v4` with atomic local commits per task; push to remote only when explicitly requested.

---

## 3. Hardened Technical Invariants (`SC-01` – `SC-22` Highlights)

| Range | Key Invariants Enforced |
| --- | --- |
| `SC-01` | Multi-branch Alembic discovery in `platform/migrations/env.py` with distinct `branch_labels`; sequential checkpoints (`0007_wave3_merge`, `0010_wave5_merge`) keep `alembic heads` at **exactly 1 head**. |
| `SC-02` | MCP `post_knowledge_search` injects a **fresh per-request UUID4** `Idempotency-Key`; RAG search responses are excluded from replayable `idempotency_keys`; `knowledge` subscribes to `file.deleted`, `file.quarantined`, `file.versioned`, and `file.share.*` and commits `is_locked_out=true` + cache purge synchronously first. |
| `SC-03` | Canonical storage lock order `files` → `storage_quotas`; ClamAV I/O outside open DB tx; `POST /files/local-upload/{token}` included; quarantine `release` requires fresh re-scan pass. `D-14` supersedes Ch. 17's mention of `?permanent=true` on `DELETE /files/{id}`. |
| `SC-04`–`SC-05` | V5.0 deferred invariants locked for Wave 7: `FORCE ROW LEVEL SECURITY` fail-closed `NULLIF(current_setting('app.current_tenant_id', true), '')::uuid`, `PLUGINS_ENABLED` allowlist, `audit_chain_head` `FOR UPDATE` serialization. |
| `SC-06`–`SC-07` | Baseline `mypy` strictness (`disallow_untyped_defs=true` on `platform_core`), outer ASGI middleware mounted directly in `core/main.py`, typed `Protocol` ports (`EncryptionProvider`, `JobsReadPort`, `NotificationsReadPort`, `HealthCheckPort`, MCP runtime dispatcher) wired at checkpoints. |
| `SC-08`–`SC-09` | Exact non-standard OpenAPI identifiers (`panel_get_auth_csrf`, `panel_post_auth_refresh`, `panel_post_auth_logout`), exact codes (`201`/`202`/`204`/`303`), strong `ETag` / `If-Match` (`428`/`412`), and 6 MFA-gated mutating admin ops with RFC 6238 time-step anti-replay in Redis Control. |
| `SC-10` | Dual-dialect SQLite readiness (`render_as_batch=True`, UTC-enforcing `UTCDateTime`, WAL + `busy_timeout`); offline SQLite benchmarks explicitly labeled **`LOCAL_SQLITE_ONLY`**. |
| `SC-11` | Payments cap `amount`/`refunded <= 9007199254740991`, `FOR UPDATE` refund sum check, ban blind retry on `unknown` refund, `intent.subject == user_id`, strip callback params (`Authority`, `trackId`, `trans_id`, `amount`) from `303` redirect & logs, Redis-backed circuit breaker with warning fallback. |
| `SC-12` | Idempotency `in_progress` row returns `409 IDEMPOTENCY_IN_PROGRESS` and is evaluated **before** `If-Match`; AI single-statement SQL conditional budget reserve + `NUMERIC(18,6)` micro-USD cost + RFC 8785 canonical HITL digest; Bridge `json.loads(..., object_pairs_hook=...)` duplicate-key rejection + hidden `Grant.version`. |
| `SC-13` | WS ticket digest bound to `(principal_id, session_id, audience)` in Redis Control; persisted/epoch-prefixed monotonic `seq`; `control.session_revoked` instant disconnect; explicit close codes `4401`, `4403`, `4408`. |
| `SC-14`, `SC-20` | V5.0/V5.1 deferred invariants locked for Waves 7–8: connect-time IP-pinned SSRF guard, Iranian PII checksum redaction, `AES-256-GCM` envelope encryption, Kill Switch `<= 2s`, workflow caps & DLQ, asymmetric signed Control Plane policy manifest, default-deny `public_only` Semantic Cache. |
| `SC-17` | Repo-root config layout (`--env-file ../.env` for `platform/compose.yaml`); full Release 1 artifact suite maintained in `docs/`. |
| `SC-18` | OTP remains off generic HTTP notification history; `push` returns `503 CHANNEL_DISABLED`; Persian Unicode normalization (`ی`/`ک`, ZWNJ) & unbalanced Bidi override stripping; `post_knowledge_search` silently clamps `limit <= 5`. |
| `SC-19` | Official `mcp` SDK pinned in `pyproject.toml` `[mcp]` extra; `generate-client` is a thin alias over `generate-sdk`. |
| `SC-21` | Intentionally deferred V4.1+ items: `GET /ai/runs`, `POST /admin/ai/runs/{id}/cancel`, structured citation fields on `Answer`, `outputSchema`/`structuredContent` in `MCP.json`, and `put_admin_roles_id` MFA/If-Match/Idempotency hardening. |
| `SC-22` | Raw `docs/contracts/MCP.json` extracted verbatim from `Backend_Core_Platform_V4_FA.zip` for automated contract parity verification. |

---

## 4. Discrepancy Resolution Summary (`D-01` – `D-14`)

Full mapping lives in [IMPLEMENTATION_MATRIX.md](IMPLEMENTATION_MATRIX.md). Highlights: `D-01` (`ADR-01` layout), `D-02` (V4 strict sync storage + V4.1 additive), `D-03` (`realtime` untagged in V4, tagged in V4.1), `D-04` (MCP `Idempotency-Key` injection + `limit` clamp `100`/`5`), `D-05` (42/43 `additionalProperties: false`), `D-06` (4-value AI `task` enum), `D-07` (`push` `503 CHANNEL_DISABLED`), `D-08` (CLI `enroll-admin-mfa`), `D-09` (`ADR-08` RPO/RTO), `D-10` (legacy env key deprecation), `D-11` (historical chapter gaps preserved), `D-12` (live OpenAPI hides disabled modules), `D-13` (concurrency normalization + `flags` V4 compat), `D-14` (soft-delete only on `DELETE /files/{id}` + `amount >= 1` IRR).
