# Resume Guide — BackendPlatform

## Current State

- **Branch:** `feat/backend-core-platform-v4`
- **Completed:** Waves 1–3 (`T-1.1` through `T-3.5`; `T-3.5` changes are ready in the working tree for parent review/commit)
- **Alembic Head:** `0007_wave3_merge` (single merged head across `core`, `audit`, `identity`, `admin`, `jobs`, `notifications`, `storage`)
- **Latest Test Suite Run:** `153 passed, 1 failed` (`154` total) — `tests/integration/test_wave3_wiring.py` `6/6` passed; sole failure is pre-existing hardcoded head assertion in `tests/integration/test_outbox_jobs.py:104` (`assert heads[0] == "0005_jobs"`).
- **Static Checks:** `ruff` clean (`0` errors), `mypy` clean (`0` errors in `131` files), `compileall` clean (`0` exit).

## Pre-Next-Step Housekeeping

1. Relax `tests/integration/test_outbox_jobs.py:104` (`assert heads[0] == "0005_jobs"`) following commit `9ff5690`, then re-run `.venv\Scripts\pytest.exe -q` to reach `154 passed`.
2. Commit `T-3.5` changes on `feat/backend-core-platform-v4` and update `.agents/state/epic-state.json` / `docs/BackendPlatform_Master_Roadmap.md` (`T-3.5` complete, `activeTask: "T-4.1"`).

## Exact Next Step

- **Task `T-4.1` — Payment Intents, 3 Provider Adapters, Reconciliation & Refunds (`billing` 11 ops)**
  - **Stages:** `STAGE 10`, `STAGE 13` (billing subset)
  - **Prerequisites:** `T-3.5`
  - **Model Tier:** `inherit` | **Execution Mode:** Sequential (`Workspace: inherit`)
  - **File Ownership:** `platform/packages/platform_payments/**`, `platform/src/billing/**`, `platform/migrations/versions/billing/**`, `platform/src/registry/bootstrap.py`, `platform/migrations/env.py`, `tests/integration/test_billing_payments.py`
  - **Key Policy (HITL Approved):** Accept late payments as paid + emit `payment.late_paid`; mark NextPay refunds `>20m` as `manual_required`.

## Deferred / External Gates

- **Deferred (Release 2):** Waves 7–8 (`T-7.1`..`T-8.4`).
- **`EXTERNAL_VERIFICATION_REQUIRED`:**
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
