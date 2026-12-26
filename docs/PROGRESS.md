# BackendPlatform Progress — Waves 1–5

- **Branch:** `feat/backend-core-platform-v4`
- **Roadmap:** `docs/BackendPlatform_Master_Roadmap.md`
- **Architectural Analysis:** `docs/BackendPlatform_Architectural_Analysis.md`
- **Current Alembic Head:** `0010_wave5_merge` (single head joining `0009_bridge`, `0009_ai`, and `0009_knowledge`)
- **OpenAPI v4.0.0 Parity:** `85/85` `operationId`s mounted when full registry enabled (+ `/mcp` mounted outside schema)
- **MCP Tool Parity:** `10/10` `docs/contracts/MCP.json` tools wired via `build_wired_mcp_dispatcher`

## Completed Tasks (Waves 1–5)

| Wave | Task | Commit / Status | Summary |
| --- | --- | --- | --- |
| Wave 1 | `T-1.1` | Done | Core scaffold, 13-element `ModuleManifest`, `ModuleRegistry`, ASGI `create_app` |
| Wave 1 | `T-1.2` | `0aa5fc7` | Async DB engine, multi-branch Alembic `env.py`, idempotency, `0001_core_initial` |
| Wave 1 | `T-1.3` | `1e7bf7b` | Dual Redis cache/control layer, ACL namespaces, 503 degradation |
| Wave 1 | `T-1.4` | `8a432e9` | Docker Compose, Nginx, PgBouncer, Redis, monitoring, and pgBackRest templates |
| Wave 2 | `T-2.1` | `b51ea4a` | Single-owner ASGI CORS, CSRF, SSRF, audit (`0002_audit`), observability |
| Wave 2 | `T-2.2` | `4736f83` | 27 auth/session ops, OTP, RS256 rotation, MFA, RBAC, `0003_identity` |
| Wave 2 | `T-2.3` | `c2a997f` | 13 core admin + 5 ops ops, MFA/ETag guards, `0004_admin` |
| Wave 2 | `QA-01` | `9ff5690` | Central `redact_string` auth-token scrubbing and historical Alembic head check relaxation |
| Wave 3 | `T-3.1` | `427f7a7` | Transactional outbox/inbox, Streams worker, lease scheduler, `0005_jobs` |
| Wave 3 | `T-3.2` | `f34ebe3` | SMS.ir, SMTP TLS, push 503 gate, direct OTP port, `0006_notifications` |
| Wave 3 | `T-3.3a` | `81c1c6f` | File Manager V4.0 core, 6 storage tables, Local/S3 adapters, `0006_storage` |
| Wave 3 | `T-3.4` | `9a6acce` | Authenticated WSS, single-use tickets, replay buffer, `control.session_revoked`, close codes |
| Wave 3 | `T-3.3b` | `67524ab` | File Manager V4.1a async confirm, local-upload, folders, quotas, quarantine, internal APIs |
| Wave 3 | `T-3.3c` | `9a87496` | File Manager V4.1b multipart, versions, purge/legal-hold, shares, preview, manifest |
| Wave 3 | `T-3.5` | `95b8297` | Wave 3 wiring (`build_wave3_registry`, `wire_wave3_ports`), `0007_wave3_merge`, service JWT scopes, Orphan GC CAS |
| Wave 4 | `T-4.1` | `ee2e778` | 11 billing ops, ZarinPal/Zibal/NextPay adapters, `payment.late_paid`, `manual_required` refunds, `0008_billing` |
| Wave 5 | `T-5.1` | `1ca6dc3` | 6 bridge ops, single-parse 16 KiB args, MFA grants, `0009_bridge` |
| Wave 5 | `T-5.2` | `b8d6581` | Read-only `/mcp` Streamable HTTP server, 10/10 `MCP.json` tools, fresh per-request RAG UUID key |
| Wave 5 | `T-5.3` | `a64cdfd` | 10 AI ops, `NUMERIC(18,6)` budget reserve, 503 isolation, RFC 8785 HITL approvals, `0009_ai` |
| Wave 5 | `T-5.4` | `a735b37` | 3 V4 knowledge ops + V4.1+ list, clean-file gate, Persian normalization, lockout-first sync, `0009_knowledge` |
| Wave 5 | `T-5.5` | Uncommitted (in working tree) | Wave 5 wiring (`WAVE5_MODULE_IDS`, `FULL_PLATFORM_MODULE_IDS`, `build_full_platform_registry`, `build_wave5_registry`, `build_wired_mcp_dispatcher`), `0010_wave5_merge`, relaxed `test_billing_payments.py` head check, `test_wave5_wiring.py` |

## T-5.5 Verification Gate Summary

- `.venv\Scripts\alembic.exe heads`: exit `0` — single head `0010_wave5_merge`
- `.venv\Scripts\ruff.exe check platform tests`: exit `0` — `All checks passed!`
- `.venv\Scripts\mypy.exe platform`: exit `0` — `Success: no issues found in 179 source files`
- `.venv\Scripts\python.exe -m compileall -q platform`: exit `0`
- `.venv\Scripts\pytest.exe -q`: exit `0` — `208 passed, 10 warnings in 119.12s` (`4/4` in `tests/integration/test_wave5_wiring.py`, `0` unexpected HTTP `5xx`)

## Notes

- Wave 5 modules (`bridge`, `mcp`, `ai`, `knowledge`) stay **disabled by default** in `build_full_platform_registry` / `build_wave5_registry` when `enabled_modules=None`, omitting all 4 modules' routes from `/openapi.json` and `/mcp` from `app.routes` while requiring zero Wave 5 secrets.
- `tests/integration/test_billing_payments.py:1005` relaxed from exact `== ["0008_billing"]` to `len(heads) == 1` + `script.get_revision("0008_billing") is not None` (matching commits `9ff5690` / `1a6ea11`).

## `EXTERNAL_VERIFICATION_REQUIRED`

- `official-mcp-sdk-wheel`: live verification against the optional official `mcp` Python SDK wheel (`backend-core-platform[mcp]`, absent offline in `.venv`)
- Live PostgreSQL (`pgvector`, `UNIQUE NULLS NOT DISTINCT`, `RLS`, `SELECT ... FOR UPDATE`, `pgBackRest` PITR)
- Live Redis dual-instance ACL and Lua scripts
- Live Docker Compose, Nginx, PgBouncer, and `pgBackRest` PITR
- Live S3/MinIO and ClamAV TCP daemon
- Live SMS.ir, SMTP, ZarinPal, Zibal, NextPay, and AI providers

## Next Step

- Wave 6 parallel batch: **`T-6.1`** (CLI generator, `doctor`, SDK generator) | **`T-6.2`** (Frontend docs, Postman, OpenAPI/MCP contract diff)
