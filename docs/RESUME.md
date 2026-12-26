# Resume Guide — BackendPlatform (Release 1 Complete)

## Current State

- **Branch:** `feat/backend-core-platform-v4`
- **Release 1 Status:** **COMPLETE** (`Waves 1–6`, **`23/23` roadmap tasks** implemented & locally verified; `T-6.3` files are in the working tree awaiting final parent commit)
- **Alembic Head:** `0010_wave5_merge` (single merged head joining 11 branch labels)
- **Contract Parity:** `85/85` OpenAPI v4.0.0 ops · `43` schemas (`42` `additionalProperties: false` + `StreamTicket`) · `5` `securitySchemes` · `34` V4.1 additive HTTP ops · `2` WSS endpoints · `10/10` `docs/contracts/MCP.json` tools
- **Benchmark Artifact:** `platform/artifacts/load_benchmark_local_sqlite.json` (**`LOCAL_SQLITE_ONLY`**, `0` errors, `0` unexpected `5xx`, `0` duplicate financial effects, `0` cross-app leaks, WS `p95=5.671ms`)

## Final Verification Gate (`T-6.3`, `task-131`)

- `.venv\Scripts\ruff.exe check platform tests`: exit `0` — `All checks passed!`
- `.venv\Scripts\mypy.exe platform`: exit `0` — `Success: no issues found in 181 source files`
- `.venv\Scripts\python.exe -m compileall -q platform`: exit `0`
- `.venv\Scripts\alembic.exe heads`: exit `0` — single head `0010_wave5_merge`
- `.venv\Scripts\python.exe platform\docs\contract_diff.py`: exit `0` (`openapi_v4_strict` + `mcp_catalog_parity`)
- `.venv\Scripts\pytest.exe -q`: exit `0` — **`227 passed, 17 warnings in 314.07s (0:05:14)`**

## Release 1 Documentation Suite

- [IMPLEMENTATION_MATRIX.md](IMPLEMENTATION_MATRIX.md) — `STAGE 00`–`24`, `85/85` V4 ops, `10/10` MCP tools, Ch. 17 V4.1a+b routes, `D-01`–`D-14`
- [TEST_RESULTS.md](TEST_RESULTS.md) — exact gate outputs & `10`/`50`/`100 VU` `LOCAL_SQLITE_ONLY` benchmark table
- [KNOWN_ISSUES.md](KNOWN_ISSUES.md) — `EXTERNAL_VERIFICATION_REQUIRED` blockers, deferred Waves 7–8 / `SC-21`, warnings & packaging notes
- [DECISIONS.md](DECISIONS.md) — `ADR-01`–`08`, 5 locked HITL decisions, `SC-01`–`22` highlights
- [WALKTHROUGH.md](WALKTHROUGH.md) — architecture overview, Windows PowerShell 5.1 quickstart, Go-Live checklist
- [PROGRESS.md](PROGRESS.md) — full task history (`T-1.1` through `T-6.3`)

## Deferred Scope & Hard Go-Live Blockers

- **Deferred (Release 2–3):** Wave 7 (`V5.0`: `T-7.1`, `T-7.2`, `T-7.3a`, `T-7.3b`, `T-7.4`) and Wave 8 (`V5.1`: `T-8.1`, `T-8.2`, `T-8.3`, `T-8.4`).
- **`EXTERNAL_VERIFICATION_REQUIRED` (hard Go-Live blockers):**
  - Live PostgreSQL 16+ (`pgvector`, `UNIQUE NULLS NOT DISTINCT`, `RLS`, `SELECT ... FOR UPDATE`, PgBouncer)
  - Live Dual Redis (`allkeys-lru` vs `noeviction` + AOF, ACLs, Lua, multi-replica Pub/Sub)
  - Live Docker Compose, Nginx, Prometheus/Grafana/Alertmanager/OTel
  - Live `pgBackRest` PITR backup & isolated restore drill (`RPO <= 5m`, `RTO <= 60m`)
  - Live MinIO/S3 & ClamAV TCP daemon
  - Official `mcp` Python SDK wheel (`backend-core-platform[mcp]`, absent offline)
  - Live/sandbox SMS.ir, SMTP TLS, ZarinPal V4, Zibal, NextPay, and AI HTTP providers
  - Production multi-worker PG/PgBouncer/Redis/Nginx load & SLO benchmarks

## Housekeeping & Next Action

1. Parent agent: commit `T-6.3` working-tree files on `feat/backend-core-platform-v4` and tick `T-6.3` in `docs/BackendPlatform_Master_Roadmap.md` + `.agents/state/epic-state.json`.
2. Next milestone: Execute staging `EXTERNAL_VERIFICATION_REQUIRED` Go-Live checklist, or explicitly approve starting Release 2 (`Wave 7 / V5.0`).
