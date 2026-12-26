# BackendPlatform Progress — Waves 1–3

- **Branch:** `feat/backend-core-platform-v4`
- **Roadmap:** `docs/BackendPlatform_Master_Roadmap.md`
- **Architectural Analysis:** `docs/BackendPlatform_Architectural_Analysis.md`
- **Current Alembic Head:** `0007_wave3_merge` (single head joining `0006_notifications` and `0006_storage`)

## Completed Tasks (Waves 1–3)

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
| Wave 3 | `T-3.5` | Uncommitted (in working tree) | Wave 3 wiring (`build_wave3_registry`, `wire_wave3_ports`), `0007_wave3_merge`, surgical service JWT scope & Orphan GC CAS fixes, `test_wave3_wiring.py` |

## T-3.5 Verification Gate Summary

- `.venv\Scripts\alembic.exe heads`: exit `0` — single head `0007_wave3_merge`
- `.venv\Scripts\ruff.exe check platform tests`: exit `0` — `All checks passed!`
- `.venv\Scripts\mypy.exe platform`: exit `0` — `Success: no issues found in 131 source files`
- `.venv\Scripts\python.exe -m compileall -q platform`: exit `0`
- `.venv\Scripts\pytest.exe -q`: `153 passed, 1 failed` (`154` total; all `6/6` tests in `tests/integration/test_wave3_wiring.py` passed)
  - Sole failure (outside `T-3.5` File Ownership): `tests/integration/test_outbox_jobs.py:104` (`assert heads[0] == "0005_jobs"` fails because single head is now `0007_wave3_merge`). Fix matches commit `9ff5690` (`assert len(heads) == 1` is already on line 103 and `script.get_revision("0005_jobs")` on line 106).

## Surgical Fixes Applied in `T-3.5`

- `platform/src/identity/service.py`: `authenticate_service_token` parses verified `scopes` (`list[str]`) or space-delimited `scope` (`str`) claims into `ServicePrincipal.permissions` while keeping strict `RS256`, banned-header, `kid` ring, `iss`, `aud == {app_id}-service`, `typ == "service"`, and allowlisted-claim checks.
- `platform/src/storage/repository.py`: `release_expired_pending_uploads` performs a conditional `UPDATE files SET scan_state = 'expired', version = version + 1, updated_at = :now WHERE id = :id AND scan_state = 'pending_upload' AND upload_expires_at IS NOT NULL AND upload_expires_at <= :now` and only releases `reserved_bytes` / updates versions / emits `file.purged` / deletes objects when `rowcount == 1`.

## Optional Follow-Up (Outside `T-3.5` Ownership)

- Relax hardcoded `assert heads[0] == "0005_jobs"` in `tests/integration/test_outbox_jobs.py:104` (same pattern as commit `9ff5690`).
- Optionally add first-class `verify_service_token()` / `issue_service_token()` methods on `JwtKeyManager` (`platform/packages/platform_identity/jwt_keys.py`) to avoid duplicating header/signature verification inside `IdentityService`.

## `EXTERNAL_VERIFICATION_REQUIRED`

- Live PostgreSQL (`pgvector`, `UNIQUE NULLS NOT DISTINCT`, `RLS`, `SELECT ... FOR UPDATE`, `pgBackRest` PITR)
- Live Redis dual-instance ACL and Lua scripts
- Live Docker Compose, Nginx, PgBouncer, and `pgBackRest` PITR
- Live S3/MinIO and ClamAV TCP daemon
- Live SMS.ir, SMTP, ZarinPal, Zibal, NextPay, and AI providers
