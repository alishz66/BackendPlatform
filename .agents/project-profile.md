# Project Profile — BackendPlatform

> Auto-generated during `/orchestrator` Phase 1 discovery for `d:\Projects\personal\BackendPlatform`.

```yaml
projectName: BackendPlatform
repoRoot: d:\Projects\personal\BackendPlatform
stack: python-fastapi-postgres-redis
architecture: modular-monolith-plus-versioned-packages
contractBaseline: OpenAPI 3.1.0 (v4.0.0) — 82 paths, 85 operations, 43 schemas, 5 securitySchemes, 10 MCP tools
pythonCommand: py -3
pythonVersion: 3.13.3
buildCommand: .venv\Scripts\python.exe -m compileall -q platform
testCommand: .venv\Scripts\pytest.exe -q
lintCommand: .venv\Scripts\ruff.exe check platform tests
typecheckCommand: .venv\Scripts\mypy.exe platform
lintScope: changed
reviewMode: auto
frontendTests: none
browserVerification: false
hitlPolicy: consolidated
issueTracker: none
gitHost: github
remoteUrl: https://github.com/alishz66/BackendPlatform
defaultBranch: main
docsDir: docs
adrDir: docs
demoUiDir: platform/demo_ui
devEntrypoint: core.dev_runtime:create_local_dev_app
workspaceRules: AGENTS.md, .agents/rules/demo-ui-sync.md
domainSkillsDir: .agents/skills
```

## Host Environment Notes (Windows 11)
- `python` in system `PATH` resolves to legacy `C:\Python27\python.exe`; **always invoke `py -3` or `.venv\Scripts\python.exe`**.
- **Available on host:** `git` (`C:\Program Files\Git\cmd\git.exe`), `node`/`npm`, `py -3` (`Python 3.13.3`, `pip 25.0.1`), `redis-cli` (`C:\Program Files\Redis\redis-cli.exe`).
- **NOT currently in host `PATH`:** `docker`, `uv`, `psql`, `pytest`, `ruff`, `mypy`.
- **Execution strategy (local dev/test):** Create `.venv` with `py -3 -m venv .venv`, install locked packages + dev tools (`pytest`, `pytest-asyncio`, `ruff`, `mypy`, `httpx`) via `pip`, and execute all unit/contract/integration/security tests using dual-mode adapters (`SQLite Async` / in-memory Redis Streams & Control / mocked SMS.ir, SMTP, ZarinPal, Zibal, NextPay, S3/MinIO, ClamAV, AI providers) while generating production-grade `Docker Compose`, `PostgreSQL` + `pgvector`, `PgBouncer`, `Redis` dual-instance, `Nginx`, `Prometheus/Grafana/Alertmanager/OTel`, and `pgBackRest` templates.
- **External verification gate:** Live PostgreSQL (`pgvector`, `UNIQUE NULLS NOT DISTINCT`, `RLS`, `SELECT ... FOR UPDATE`, `pgBackRest` PITR), live Redis dual-instance ACL/Lua, live ClamAV/MinIO, and real SMS.ir/SMTP/payment/AI provider calls remain marked `EXTERNAL_VERIFICATION_REQUIRED` until executed against Docker/real staging services.
