# Architectural Walkthrough & Operations Guide — BackendPlatform

> **Release:** Release 1 (`V4.0 Core + V4.1 File Manager + V5 High-ROI Tooling`)  
> **Branch:** `feat/backend-core-platform-v4`  
> **Alembic Head:** `0010_wave5_merge` (single merged head)  
> **Contract Parity:** `85/85` OpenAPI v4.0.0 ops + `34` V4.1 additive HTTP ops + `2` WSS endpoints + `10/10` MCP tools

---

## 1. Architecture Overview

BackendPlatform is a reusable, business-independent Python (`3.13+`) modular monolith paired with reusable zero-business packages under `platform/packages/`:

```text
BackendPlatform/
├── pyproject.toml / requirements.lock / alembic.ini / .env.example
├── tests/                          # unit, contracts, integration, security, performance
├── docs/                           # architecture, roadmap, matrices, OpenAPI/MCP baselines
└── platform/
    ├── cli.py                      # 16 CLI commands (scaffold, migrate, doctor, SDK, MFA, DR)
    ├── compose*.yaml               # dev / test / prod Docker Compose templates (--env-file ../.env)
    ├── templates/app/              # empty product scaffold (zero business tables/sample creds)
    ├── scripts/                    # Windows PowerShell helper scripts
    ├── docs/                       # V4 strict + V4.1 additive specs, contract_diff, Postman, guides
    ├── artifacts/                  # LOCAL_SQLITE_ONLY benchmark JSON artifact
    ├── infrastructure/             # Nginx, PG+pgvector, PgBouncer, Redis, monitoring, pgBackRest
    ├── migrations/                 # multi-branch Alembic revisions -> single head 0010_wave5_merge
    ├── packages/                   # platform_core, _db, _identity, _access, _jobs, _notifications,
    │                               # _observability, _payments, _storage
    └── src/                        # core, configuration, registry, feature_flags, database, cache,
                                    # security, audit, identity, authorization, administration,
                                    # monitoring, events, jobs, scheduler, notifications, storage,
                                    # realtime, billing, bridge, mcp, ai, approvals, knowledge
```

### Core Boot vs Full Platform

- **Zero-business core boot:** `core/main.py` boots with only `/api/v1/health/live`, `/api/v1/health/ready`, and `/api/v1/config` — zero DB, Redis, AI, or payment secrets required.
- **13-Element `ModuleManifest` Registry (`registry/bootstrap.py`):** DAG topological cycle check (`StartupError`); disabled modules omit all routes from `/openapi.json`, spawn zero workers, and require zero secrets. Wave 5 modules (`bridge`, `mcp`, `ai`, `knowledge`) stay disabled by default unless explicitly enabled.
- **Single-Owner Security (`ADR-03`):** Outer ASGI CORS middleware owns all CORS headers (including `OPTIONS` and `4xx`/`5xx`), trusted host & `TRUSTED_PROXY_IPS`, security headers, `MAX_BODY_BYTES=1MB` (bypassed only on dedicated upload route), CSRF bound to session, and structured JSON log redaction.
- **Dual Redis (`ADR-02`):** `REDIS_CACHE_URL_FILE` (`allkeys-lru`) degrades gracefully to DB loader on outage; `REDIS_CONTROL_URL_FILE` (`noeviction` + AOF) fails closed with `503` for OTP, rate-limit, cooldown, WS tickets, and Streams.
- **Data Durability & Async Events (`ADR-05`):** Domain mutations + `outbox` commit in one TX; Redis Streams relay + consumer `inbox` `UNIQUE(consumer_name, event_id)` + exponential backoff + DLQ + lease-based scheduler.
- **Generic Payments (`ADR-04`):** Strictly `int64` IRR (`1..9007199254740991`), `ZarinPal V4`, `Zibal`, `NextPay` (isolated `IRR->IRT` % 10 guard, `10m` verify / `20m` refund, `>20m` -> `manual_required`), `payment.late_paid`, stripped `303` callback redirects, Redis circuit breaker, and two-person MFA refunds.
- **Full File Manager (`ADR-06`):** 6 tables (`file_folders`, `files`, `file_versions`, `file_shares`, `storage_quotas`, `file_derivatives`), strict V4 sync AV (`<= 25 MiB`, `<= 15s`) + additive V4.1a `confirm-async` (`202`), folders, quotas, quarantine re-scan release, V4.1b multipart (`files` → `storage_quotas` lock order), versions, trash/purge (`legal_hold`), HMAC shares, and previews.
- **Realtime WSS:** Single-use tickets (`<= 30s`, bound to `(principal_id, session_id, audience)`), first-frame `auth`, epoch-prefixed monotonic `seq`, 15m replay buffer, `sync_required` (`4408`), and `control.session_revoked` instant disconnect.
- **AI, RAG, Bridge & MCP:** One-way MFA-accepted `bridge` grants (16 KiB single-parse JSON, zero forwarded user JWT); read-only `/mcp` Streamable HTTP with `10/10` `MCP.json` tools + fresh per-request RAG UUID keys; optional `ai` (`NUMERIC(18,6)` budget reserve, `503 AI_UNAVAILABLE` isolation, RFC 8785 HITL approvals); `knowledge` RAG (clean-file gate, Persian normalization, unbalanced Bidi stripping, lockout-first sync).

---

## 2. Local Quickstart (Windows PowerShell 5.1)

> On hosts where `python` resolves to Python 2.7, always use `py -3` or `.venv\Scripts\python.exe`. PowerShell 5.1 uses `;` instead of `&&`/`||`.

```powershell
Set-Location D:\Projects\personal\BackendPlatform

# 1. Virtual environment (one-time)
py -3 -m venv .venv
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -e ".[dev]"

# 2. Scaffold an empty product app into a temp directory
.venv\Scripts\python.exe platform\cli.py create-app demo-svc --out .\.tmp\demo-svc

# 3. Inspect modules & run platform doctor
.venv\Scripts\python.exe platform\cli.py list-modules --format table
.venv\Scripts\python.exe platform\cli.py doctor

# 4. Run full verification gate
.venv\Scripts\ruff.exe check platform tests
.venv\Scripts\mypy.exe platform
.venv\Scripts\python.exe -m compileall -q platform
.venv\Scripts\alembic.exe heads
.venv\Scripts\python.exe platform\docs\contract_diff.py
.venv\Scripts\pytest.exe -q
```

### CLI & SDK Generation

```powershell
# Out-of-band admin MFA enrollment (D-08; never exposed over HTTP)
.venv\Scripts\python.exe platform\cli.py enroll-admin-mfa --user-id admin-1 --issuer BackendPlatform --out .\.tmp\admin_mfa.json

# Generate strict/additive OpenAPI & typed SDKs (generate-client aliases generate-sdk)
.venv\Scripts\python.exe platform\cli.py generate-openapi --out .\.tmp\openapi.json
.venv\Scripts\python.exe platform\cli.py generate-sdk --target angular --out .\.tmp\sdk-angular
.venv\Scripts\python.exe platform\cli.py generate-sdk --target flutter --out .\.tmp\sdk-flutter
.venv\Scripts\python.exe platform\cli.py generate-sdk --target python --out .\.tmp\sdk-python

# Non-destructive DR dry-run (refuses live DB paths)
.venv\Scripts\python.exe platform\cli.py backup --stanza core --out .\.tmp\backup
.venv\Scripts\python.exe platform\cli.py restore-check --backup-dir .\.tmp\backup
```

### Postman & Integration Guides

Import `platform/docs/postman_collection.json` and review:
- [ROUTES_INDEX.md](../platform/docs/ROUTES_INDEX.md)
- [PERMISSION_MATRIX.md](../platform/docs/PERMISSION_MATRIX.md)
- [ERROR_CATALOG.md](../platform/docs/ERROR_CATALOG.md)
- [INTEGRATION_GUIDE.md](../platform/docs/INTEGRATION_GUIDE.md)
- [JSON_EXAMPLES.md](../platform/docs/JSON_EXAMPLES.md)
- [WINDOWS_POWERSHELL_GUIDE.md](../platform/docs/WINDOWS_POWERSHELL_GUIDE.md)

---

## 3. Production Go-Live Checklist (`EXTERNAL_VERIFICATION_REQUIRED`)

Every item below is **a hard Go-Live blocker** before accepting live traffic or payments:

1. **Docker & Compose Staging Boot:** Run `docker compose --env-file ..\.env up -d` from `platform/` with non-root containers, resource limits, internal networks, and zero public DB/Redis ports.
2. **PostgreSQL 16+ & `pgvector`:** Run `alembic upgrade head` against PG (`owner`/`migrator`/`runtime` roles, `REVOKE CONNECT FROM PUBLIC`), verify `UNIQUE NULLS NOT DISTINCT` on `file_folders`, real `SELECT ... FOR UPDATE` MVCC concurrency, PgBouncer transaction pooling, and `pgvector` ANN recall.
3. **Dual Redis (`cache` vs `control`):** Confirm `allkeys-lru` vs `noeviction` + AOF persistence, per-app ACL prefixes (no `FLUSHALL`/`KEYS`/`CONFIG`), and live Lua scripts for OTP, rate-limits, and TOTP anti-replay.
4. **Object Storage & Antivirus:** Verify live MinIO/S3 SigV4 presigned uploads, multipart `ListParts`, Nginx `X-Accel-Redirect`, and ClamAV TCP daemon EICAR quarantine + fresh re-scan before release.
5. **Disaster Recovery (`ADR-08`):** Run `pgBackRest` full/diff/WAL (`archive_timeout=60s`) backup + isolated restore drill measuring actual `RPO <= 5m` and `RTO <= 60m`, post-PITR `storage-reconcile`, gateway reconciliation, and Redis namespace bump.
6. **External Providers & Official MCP SDK:** Install `.[pg,s3,ai,mcp,media,otel]`, validate official `mcp` Python SDK wheel against `/mcp` Streamable HTTP, and execute sandbox/staging smoke tests for SMS.ir, SMTP TLS, ZarinPal V4, Zibal, NextPay, and enabled AI providers.
7. **Production Load & Observability:** Re-run load/SLO benchmarks (`10`/`50`/`100+` VU) against full Docker PG + PgBouncer + dual Redis + Nginx stack; confirm Prometheus scrapes, Grafana dashboards, Alertmanager thresholds, OTel traces, and zero duplicate CORS headers.
8. **Security Sign-off:** Generate production `*_FILE` secrets (rotate out of dev/test), set `DEBUG=false`, `DOCS_ENABLED=false`, `MOCK_MODE=false`, `SANDBOX_MODE=false`, `ALLOWED_HOSTS`, exact `WEB_ORIGINS`/`ADMIN_ORIGINS`/`WS_ALLOWED_ORIGINS`, and verify zero secret leakage in logs.
