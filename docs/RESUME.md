# Resume Guide — BackendPlatform

## Current State

- **Branch:** `feat/backend-core-platform-v4`
- **Completed:** Waves 1–5 (`T-1.1` through `T-5.5`; `T-5.5` changes are ready in the working tree for parent review/commit)
- **Alembic Head:** `0010_wave5_merge` (single merged head joining `0009_bridge`, `0009_ai`, and `0009_knowledge`)
- **Contract Parity:** `85/85` OpenAPI v4.0.0 `operationId`s mounted on full registry + `/mcp` mounted outside schema + `10/10` `docs/contracts/MCP.json` tools wired via `build_wired_mcp_dispatcher`
- **Latest Verification Gate:**
  - `alembic heads`: exit `0` — single head `0010_wave5_merge`
  - `ruff check platform tests`: exit `0` — `All checks passed!`
  - `mypy platform`: exit `0` — `Success: no issues found in 179 source files`
  - `python -m compileall -q platform`: exit `0`
  - `pytest -q`: exit `0` — `208 passed, 10 warnings in 119.12s` (`4/4` in `tests/integration/test_wave5_wiring.py`)

## Pre-Next-Step Housekeeping

1. Commit `T-5.5` changes on `feat/backend-core-platform-v4`.
2. Update `.agents/state/epic-state.json` and `docs/BackendPlatform_Master_Roadmap.md` (`T-5.5` complete, advance to Wave 6 `T-6.1` | `T-6.2`).

## Exact Next Step

Wave 6 parallel batch (`Workspace: share`):

- **`T-6.1` — CLI (`cli.py` 13+ Commands incl. `doctor` & SDK Generator) & Empty App Template**
  - **File Ownership:** `platform/cli.py`, `platform/templates/**`, `platform/scripts/**`, `tests/unit/test_cli_generator.py`
- **`T-6.2` — Frontend Integration Docs, Postman Collection & OpenAPI/MCP Contract Diff**
  - **File Ownership:** `platform/docs/**`, `tests/contracts/test_openapi_contract_parity.py`

Followed sequentially by `T-6.3` (security/isolation suite, local load benchmark, final coverage matrix).

## Deferred / External Gates

- **Deferred (Release 2–3):** Waves 7–8 (`T-7.1`..`T-8.4`).
- **`EXTERNAL_VERIFICATION_REQUIRED`:**
  - `official-mcp-sdk-wheel`: optional official `mcp` Python SDK wheel (`backend-core-platform[mcp]`, absent offline in `.venv`)
  - Live PostgreSQL (`pgvector`, `UNIQUE NULLS NOT DISTINCT`, `RLS`, `SELECT ... FOR UPDATE`, `pgBackRest` PITR)
  - Live Redis dual-instance ACL/Lua
  - Live Docker Compose, Nginx, PgBouncer, `pgBackRest`
  - Live S3/MinIO and ClamAV
  - Live SMS.ir, SMTP, ZarinPal, Zibal, NextPay, and AI provider calls

## Local Verification Commands (Windows `.venv`)

```powershell
.venv\Scripts\alembic.exe heads
.venv\Scripts\ruff.exe check platform tests
.venv\Scripts\mypy.exe platform
.venv\Scripts\python.exe -m compileall -q platform
.venv\Scripts\pytest.exe -q
```
