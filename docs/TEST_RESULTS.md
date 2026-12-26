# Test & Benchmark Results — BackendPlatform (Release 1: `V4.0 + V4.1`)

> **Branch:** `feat/backend-core-platform-v4`  
> **Task:** `T-6.3` (Final Release 1 Gate)  
> **Environment:** Windows 11 (`Windows-10-10.0.17763-SP0`), `.venv` Python `3.13.3`, `pytest-9.2.0`, `aiosqlite` WAL, `InMemoryRedisBackend`, mocked external services  
> **Benchmark Label:** **`LOCAL_SQLITE_ONLY` (`SC-10`)** — NOT a substitute for production PostgreSQL/PgBouncer/Redis/Nginx load testing (`EXTERNAL_VERIFICATION_REQUIRED`).

---

## 1. Full Repository Verification Gate (`task-131`)

| # | Command | Exit Code | Exact Output Summary |
| ---: | --- | ---: | --- |
| 1 | `.venv\Scripts\ruff.exe check platform tests` | `0` | `All checks passed!` |
| 2 | `.venv\Scripts\mypy.exe platform` | `0` | `Success: no issues found in 181 source files` |
| 3 | `.venv\Scripts\python.exe -m compileall -q platform` | `0` | Clean bytecode compilation across `platform/` |
| 4 | `.venv\Scripts\alembic.exe heads` | `0` | Single head: `0010_wave5_merge (ai, notifications, jobs, billing, knowledge, storage, identity, bridge, audit, admin, core) (head)` |
| 5 | `.venv\Scripts\python.exe platform\docs\contract_diff.py` | `0` | `[PASS] openapi_v4_strict`: `paths=82, operations=85, schemas=43, additional_properties_false=42, security_schemes=5, idempotency_key_ops=25, if_match_ops=1, x_permission_eq_opid=39` · `[PASS] mcp_catalog_parity`: `baseline_tools=10, catalog_tools=10` |
| 6 | `.venv\Scripts\pytest.exe -q` | `0` | `227 passed, 17 warnings in 314.07s (0:05:14)` — **`0` unexpected HTTP `5xx`** |

### Warnings Recorded (`17` total, all non-blocking)

- `1x` `StarletteDeprecationWarning` (`fastapi/testclient.py:1`): `Using httpx with starlette.testclient is deprecated; install httpx2 instead.`
- `15x` `DeprecationWarning` (`httpx/_client.py:1768`, `httpx/_client.py:1859`): per-request `cookies=<...>` in `tests/security/test_auth_sessions.py` (`9`) and `tests/security/test_isolation_concurrency.py` (`6`).
- `1x` `ResourceWarning`: `unclosed database in <sqlite3.Connection ...>` collected during `tests/unit/test_core_foundation.py` (from prior CLI unit test helper GC).

---

## 2. New T-6.3 Security, Isolation, Concurrency & Chaos Suite

File: [test_isolation_concurrency.py](../tests/security/test_isolation_concurrency.py) (standalone run: `4 passed, 7 warnings in 18.30s`):

| Test | Scenarios Verified | Result |
| --- | --- | --- |
| `test_dual_app_isolation_jwt_cookie_file_redis_bridge_rag` | Dual apps (`app_a` vs `app_b`) with separate SQLite DBs, RS256 keypairs/audiences, `KeyNamespace` prefixes (`prod:app_a:v4:` vs `prod:app_b:v4:` on shared Redis backend), and storage roots. Cross-app rejection asserted for user JWT (`401`), admin JWT (`401`), user-on-admin (`401`), admin refresh cookie (`401`), file ID (`404` + missing in peer root), Redis cache/OTP/rate-limit, unapproved/wrong-target bridge grant (`403`/`404`/`401`), and RAG search (`INSUFFICIENT_EVIDENCE_TEXT`) + cross-app ingestion (`403`/`404`). | `PASS` |
| `test_otp_verify_and_refresh_reuse_concurrency_races` | `20` parallel Persian-digit OTP verifies -> strictly `1x 200`, `19x 401`, zero raw OTP in logs/DB. `10` parallel refreshes with `R1` -> `1x 200`, `9x 401 REFRESH_REUSED`, full session/token revocation committed before `401`, subsequent `R2` rejected `401`. | `PASS` |
| `test_payment_callback_vs_reconcile_and_storage_multipart_gc_races` | Concurrent ZarinPal callback (`303`, `Authority=` stripped) vs admin reconcile (`200`) -> `paid` once, exactly `1` `payment.paid` outbox row. Concurrent multipart `complete` vs `abort` vs `Orphan GC` -> zero exceptions/5xx, `reserved_bytes == 0`, zero double-free. | `PASS` |
| `test_redis_outage_ws_gap_4408_ai_503_and_restore_check_dry_run` | WS replay gap past 15m window -> `sync_required` (`replay_gap`) + close `4408`. AI `503 AI_UNAVAILABLE` leaves `/health/live` & `/config` `200`. Redis Cache outage degrades gracefully to loader; Redis Control outage fails closed `503` on OTP/ticket/rate-limit. `cli.py restore-check --dry-run` verifies backup manifest (`ok=true`) and refuses live PGDATA directory (`exit 1`). | `PASS` |

---

## 3. Local Load & SLO Benchmark — **`LOCAL_SQLITE_ONLY` (`SC-10`)**

Authoritative on-disk artifact: [load_benchmark_local_sqlite.json](../platform/artifacts/load_benchmark_local_sqlite.json)  
Executed at: **`2026-12-26T21:32:39.436442Z`** (during full `pytest -q` suite `task-131`)  
Test file: [test_load_slo.py](../tests/performance/test_load_slo.py)  
Mix: **`70% read / 20% write / 10% sensitive`** (`GET /me`, `GET /config`, `GET /payments/providers`, `GET /intents/{id}/status` | `POST /internal/intents` | `POST /realtime/tickets`)

| Tier (VUs) | Reqs (R/W/S) | Wall (s) | RPS | Read `p50`/`p95`/`p99` (ms) | Write `p50`/`p95`/`p99` (ms) | Sensitive `p50`/`p95`/`p99` (ms) | Overall `p50`/`p95`/`p99` (ms) | Errors / `5xx` |
| ---: | --- | ---: | ---: | --- | --- | --- | --- | --- |
| **10 VU** | `100` (`70`/`20`/`10`) | `3.1015` | **`32.24`** | `342.702` / `608.688` / `711.313` | `180.367` / `791.12` / `881.304` | `32.848` / `38.243` / `40.13` | `158.963` / `628.463` / `786.374` | `0` / `0` |
| **50 VU** | `300` (`210`/`60`/`30`) | `9.207` | **`32.58`** | `811.048` / `2567.708` / `3433.157` | `2331.665` / `4734.15` / `5068.395` | `271.524` / `1169.725` / `1483.288` | `1055.325` / `3447.063` / `4727.626` | `0` / `0` |
| **100 VU** | `400` (`280`/`80`/`40`) | `12.0313` | **`33.25`** | `2044.366` / `5342.602` / `6567.617` | `3346.212` / `7263.225` / `8204.656` | `328.361` / `2545.208` / `3574.383` | `2087.463` / `5943.471` / `7260.085` | `0` / `0` |

### WebSocket Delivery Latency (`20` samples, in-process `TestClient` WSS)

- `min=3.738ms` · `p50=4.352ms` · **`p95=5.671ms`** (target `< 1000.0ms`, `meets_target=true`) · `p99=5.696ms` · `max=5.703ms`

### Integrity & SLO Comparison

- **Financial Integrity:** `1` seeded intent + `160` concurrent `POST /internal/intents` writes = **`161` DB rows**, **`0` duplicate financial effects**.
- **Cross-App Leaks:** **`0`**.
- **Production SLO Targets (reference):** Read `p95 < 200ms`, `p99 < 600ms`; Internal Write `p95 < 400ms`; WS delivery `p95 < 1s`.
- **Honest Interpretation (`LOCAL_SQLITE_ONLY`):**
  - Under the **full-suite artifact run** above (`21:32:39Z`), CPU contention + single-writer SQLite WAL (`aiosqlite`) held throughput flat at `32.24–33.25 RPS`, so HTTP latency at `10`/`50`/`100 VU` exceeded the production PostgreSQL targets (while WS delivery passed at `5.671ms` `p95` and error/`5xx`/duplicate counts were all `0`).
  - In an **earlier standalone run** (`21:23:21Z`, `task-97`, not the final persisted file), `10 VU` measured **`104.7 RPS`** (`read p95=164.692ms`, `read p99=196.163ms`, `write p95=292.971ms` — meeting all `10 VU` targets), `50 VU` measured **`103.9 RPS`** (`read p95=746.36ms`, `write p95=1429.696ms`), and `100 VU` measured **`106.27 RPS`** (`read p95=1570.755ms`, `write p95=2329.791ms`), confirming the single-writer SQLite WAL throughput plateau.
  - Re-running against multi-worker Uvicorn + PostgreSQL 16 + PgBouncer + dual Redis + Nginx remains **`EXTERNAL_VERIFICATION_REQUIRED`** (`EXT-08`).

---

## Phase 4 Final Security Audit Closeout (`commit 634ddab`)

- **`pr-security-auditor` (`pro`) Round 1:** `CHANGES_REQUESTED` (`SEC-01` CRITICAL, `SEC-02`–`SEC-07` MAJOR, `MOD-01`–`MOD-06`, `INFO-01`–`INFO-06`).
- **Remediation commit `634ddab`:** Resolved `SEC-01`..`SEC-07`, `MOD-01`..`MOD-06`, `INFO-01`, `INFO-02`, `INFO-03`, `INFO-06 (csrf_token)` with **18 new regression tests** (`tests/security/test_security_audit_fixes_a.py` + `test_security_audit_fixes_b.py`), updating `tests/contracts/test_openapi_contract_parity.py` to `35` additive ops (`PUT /files/local-upload/{token}`).
- **Post-fix Verification Gate:** `ruff=0`, `mypy=0` (`181` source files), `compileall=0`, `alembic heads == 1 (0010_wave5_merge)`, `contract_diff.py=0` (`85/85` V4.0 ops, `10/10` MCP tools), `pytest`: **244 passed** in full suite + `test_openapi_contract_parity.py` **5/5 passed** after `34 -> 35` update = **245/245 passing**.
- **`pr-security-auditor` (`pro`) Round 2 Delta Re-Audit:** **`Status: APPROVED`** (0 `CRITICAL`, 0 `MAJOR`, 4 non-blocking `MINOR` residual notes `REM-01`–`REM-04`).
