# Known Issues, Deferred Scope & External Verification Gates — BackendPlatform

> **Release:** Release 1 (`V4.0 + V4.1`)  
> **Branch:** `feat/backend-core-platform-v4`  
> **Note:** Zero unexpected HTTP `5xx` and zero unresolved local test failures remain in Release 1. Every item below is explicitly tracked with its gate owner.

---

## 1. Hard Go-Live Blockers (`EXTERNAL_VERIFICATION_REQUIRED`)

Because the local Windows 11 workstation lacks `docker`, `psql`, `pgBackRest`, `MinIO`, `ClamAV`, and live provider credentials, the following items are verified **locally via dual-mode adapters / static validation only** and MUST pass against live staging infrastructure before production Go-Live:

| ID | Component | What Remains Unproven Locally | Required Staging Verification |
| --- | --- | --- | --- |
| `EXT-01` | **PostgreSQL 16+ & `pgvector`** | `aiosqlite` cannot prove PG MVCC, `SELECT ... FOR UPDATE` row-level locks, `UNIQUE NULLS NOT DISTINCT` on `file_folders` (`RF-2`), `REVOKE CONNECT FROM PUBLIC`, role separation (`owner`/`migrator`/`runtime`), `PgBouncer` transaction pooling, or `pgvector` ANN recall. | Boot PG16+`pgvector` + PgBouncer via `platform/compose.yaml`, run `alembic upgrade head`, execute concurrent race & RAG recall checks. |
| `EXT-02` | **Dual Redis (`cache` vs `control`)** | `InMemoryRedisBackend` models contracts faithfully, not real Redis server eviction (`allkeys-lru` vs `noeviction` + AOF), ACL user enforcement, Lua execution atomicity, or multi-replica Pub/Sub fan-out. | Boot dual Redis containers, apply ACL templates, validate Lua OTP/rate-limit/TOTP scripts and failover behavior. |
| `EXT-03` | **Docker Compose, Nginx & Monitoring** | Templates validated statically by `test_infra_templates.py` and `cli.py doctor`; live runtime startup, TLS termination, WSS `Upgrade` / `90s` timeout, `X-Accel-Redirect`, Prometheus scrapes, Grafana panels, Alertmanager rules, and OTel traces not yet executed live. | Run `docker compose --env-file ..\.env up -d` from `platform/` on Docker Desktop / Linux staging. |
| `EXT-04` | **`pgBackRest` PITR DR (`ADR-08`, `D-09`)** | `cli.py backup` and `cli.py restore-check --dry-run` verify manifests and refuse live DB paths without running `pgBackRest`. | Execute full/diff/WAL (`archive_timeout=60s`) backup + isolated network restore drill measuring actual `RPO <= 5m` and `RTO <= 60m`, post-PITR `storage-reconcile`, gateway reconcile, and Redis namespace bump. |
| `EXT-05` | **Object Storage (`MinIO`/S3) & `ClamAV`** | `LocalFilesystemAdapter` and `MockClamAVScanner` pass locally; real SigV4 locked `Content-Length`/`Content-Type`, S3 multipart `ListParts`, S3 Versioning retention, and ClamAV TCP daemon EICAR detection remain untested live. | Verify live MinIO/S3 upload/multipart/abort/lifecycle + ClamAV EICAR quarantine & re-scan release. |
| `EXT-06` | **Official `mcp` Python SDK Wheel** | Optional extra `backend-core-platform[mcp]` is absent offline in `.venv` (`SC-19`). `/mcp` JSON-RPC 2.0 logic and `10/10` `MCP.json` tools are verified against local runtime dispatcher. | Install `.[mcp]` in staging image and smoke-test `/mcp` Streamable HTTP with an official MCP client over OAuth 2.1 + PKCE. |
| `EXT-07` | **External Notification, Payment & AI Providers** | Verified solely against isolated mock adapters (zero real SMS, email, charge, or paid AI calls during dev/test). | Execute sandbox/staging smoke checks for `SMS.ir`, `SMTP TLS`, `ZarinPal V4`, `Zibal` (non-sandbox merchant in prod), `NextPay` (`10m` verify / `20m` refund), and enabled AI providers (`Gemini`, `OpenAI-compatible`, `OpenRouter`, `Local`). |
| `EXT-08` | **Production Load & SLO Qualification** | Local benchmark (`platform/artifacts/load_benchmark_local_sqlite.json`) is explicitly **`LOCAL_SQLITE_ONLY`** (`SC-10`). Single-writer SQLite WAL plateaus around `~104–106 RPS`, causing `50 VU`/`100 VU` latency to exceed production targets (`read p95 < 200ms`, `write p95 < 400ms`). | Re-run load/SLO benchmarks (`10`/`50`/`100+` VU) against multi-worker Uvicorn + PG16 + PgBouncer + dual Redis + Nginx. |

---

## 2. Deferred Release 2 (`Wave 7 / V5.0`) & Release 3 (`Wave 8 / V5.1`) Scope

Per locked HITL Decision #1, the following waves remain intentionally unstarted in Release 1:

- **Wave 7 — Release 2 (`V5.0`, 5 tasks):** `T-7.1` Outgoing Webhook Engine (connect-time IP-pinned SSRF, HMAC, retry/replay), `T-7.2` Intra-App Multi-Tenancy (`FORCE ROW LEVEL SECURITY`) + Plugin SDK, `T-7.3a` AI Governance Pack (`Prompt Registry` resolving `D-06`, Iranian PII redaction, AI guardrails), `T-7.3b` Security Hardening Pack (`API Keys`, `Kill Switch <= 2s`, `AES-256-GCM` envelope encryption, `audit_chain_head` SHA-256 chain), `T-7.4` Wave 7 wiring & `wave7_merge`.
- **Wave 8 — Release 3 (`V5.1`, 4 tasks):** `T-8.1` Lightweight Workflow Engine (PG + Redis Streams), `T-8.2` Read-Only Control Plane (mTLS telemetry + asymmetric pull-signed policy manifest), `T-8.3` AI Agent Registry + Eval + strict `public_only` Semantic Cache, `T-8.4` Wave 8 wiring & `wave8_merge`.

---

## 3. Intentionally Deferred V4.1+ Contract Items (`SC-21`) & Hardening Notes

- **`GET /ai/runs`** and **`POST /admin/ai/runs/{id}/cancel`**: deferred out of strict V4.0 scope to V4.1+.
- **Structured citation fields on `Answer`**: V4.0 `Answer` keeps strictly `{excerpts, document_ids}` (`additionalProperties: false`); richer citation objects deferred to V4.1+.
- **`outputSchema` / `structuredContent` in `MCP.json`**: deferred to V4.1+ per `SC-21`.
- **`put_admin_roles_id` hardening (`SC-09`, `D-13`)**: V4.0 baseline omits `If-Match`, `Idempotency-Key`, and MFA `code` on `PUT /admin/roles/{id}`. Internal optimistic `version` check is active; full `If-Match` + `Idempotency-Key` + MFA `code` contract upgrade is queued for V4.1+.
- **`POST /internal/notifications` `push` channel (`D-07`)**: no device-token endpoints exist in V4.0; `push` is explicitly gated behind `PUSH_ADAPTER_ENABLED=false` returning `503 CHANNEL_DISABLED`.
- **Admin MFA enrollment HTTP routes (`D-08`)**: absent from V4.0 OpenAPI; handled safely out-of-band via `platform/cli.py enroll-admin-mfa`.

---

## 4. Non-Blocking Warnings & Packaging Notes

| Item | Location / Observed Signal | Impact & Guidance |
| --- | --- | --- |
| **`StarletteDeprecationWarning`** | `fastapi/testclient.py:1` — *"Using `httpx` with `starlette.testclient` is deprecated; install `httpx2` instead."* | Test-client only warning from upstream Starlette/FastAPI packaging; zero runtime production impact. Migrate test dev dependency when `httpx2` stabilizes in lockfile. |
| **`httpx` per-request `cookies=` deprecation** | `tests/security/test_auth_sessions.py`, `tests/security/test_isolation_concurrency.py` | Test-only `DeprecationWarning` from `httpx` advising client-level cookies. Harmless in Release 1; clean up in future test refactor. |
| **`sqlite3.Connection` `ResourceWarning`** | `tests/unit/test_cli_generator.py` / GC observed during `test_core_foundation.py` (`unclosed database in <sqlite3.Connection ...>`) | Minor non-deterministic GC warning in CLI unit test helper; does not affect production async DB engine disposal. |
| **`platform/src/mcp` shadowing note** | `platform/src/mcp/` shares its module name with the optional PyPI package `mcp` | Keep `platform/src` and `platform/packages` import roots explicit (`platform/cli.py` already avoids shadowing stdlib `platform`). When staging installs the official `mcp` wheel (`[mcp]` extra), validate import precedence carefully (`EXT-06`) or alias the internal package in V4.1+. |
| **Windows `python` PATH resolves to `C:\Python27`** | Host workstation environment | Always invoke `py -3` or `.venv\Scripts\python.exe`; PowerShell 5.1 requires `;` rather than `&&`/`||`. |

---

## Phase 4 Residual Minor Items (`pr-security-auditor` Round 2 — Non-Blocking)

| ID | Severity | Location | Follow-Up (V4.1+) |
| :--- | :--- | :--- | :--- |
| `REM-01` | MINOR | `platform/src/identity/service.py:475-481` | Reuse strict non-bool `int` + future-`iat` helper from `jwt_keys.py` inside `_verify_service_jwt_claims`. |
| `REM-02` | MINOR | `platform/src/storage/service_v41a.py:1395-1411` | Promote confirmed objects to immutable clean key/bucket (or pin S3 `versionId`/`ETag` + verify `sha256`) during live-S3 hardening. |
| `REM-03` | MINOR | `platform/compose.yaml:193` vs `.env.example:175` | Align `PGBACKREST_STANZA` default (`core` vs `platform`). |
| `REM-04` | MINOR | `platform/src/knowledge/service.py:205,305` | Back `cache_epoch` with Redis Control in multi-replica deployments; track Round 1 `INFO-04`/`INFO-05`/`INFO-06` cleanup items. |
