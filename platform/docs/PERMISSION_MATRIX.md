# Permission Matrix — Backend Core Platform

Authorization uses exact `x-access` tiers and `x-permission == operationId` enforcement (never tag-based checks, `D-03`). Admin sessions require distinct audience `{app_id}-admin` and `__Host-admin-rt` refresh cookie.

## 1. The 5 Built-in Admin Roles (`platform/src/authorization/roles.py`)

| Role Key | Display Name | Scope Summary | Permission Count |
|---|---|---|---|
| `product_manager` | Product Manager | Settings, feature flags, ops read, roles/user-roles, bridge manage (not accept), AI runs/usage/proposals read | 24 |
| `support` | Support | User status & revoke sessions, notifications, ops health/jobs, payments/refunds/AI run read | 13 |
| `finance` | Finance | Payments/refunds inspect, reconcile, refund request, AI usage, audit log | 9 |
| `approver` | Approver | Separation-of-duties approval for refunds, AI proposals, and bridge connections + read audit | 12 |
| `auditor` | Auditor | Strictly read-only across users, roles, settings, audit, ops, billing, bridge, AI | 20 |

> **Separation of Duties:** `post_admin_refunds_id_decision`, `post_admin_ai_proposals_id_decision`, and `post_admin_connections_id_accept` enforce `requester != approver` and require MFA TOTP step-up.

## 2. All 35 V4.0 Admin Permissions (`x-access: admin`, `x-permission == operationId`)

Legend: `PM` = `product_manager`, `SUP` = `support`, `FIN` = `finance`, `APP` = `approver`, `AUD` = `auditor`, `MFA` = body TOTP `code` required (RFC 6238 anti-replay).

| Module | Permission (`operationId`) | PM | SUP | FIN | APP | AUD | Special Gate |
|---|---|---|---|---|---|---|---|
| `core` | `get_admin_dashboard` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `core` | `get_admin_users` | ✓ | ✓ | — | — | ✓ | — |
| `core` | `get_admin_users_id` | ✓ | ✓ | — | — | ✓ | — |
| `core` | `post_admin_users_id_status` | — | ✓ | — | — | — | `Idempotency-Key` |
| `core` | `post_admin_users_id_roles` | ✓ | — | — | — | — | `MFA` + `Idempotency-Key` + anti-self-promotion |
| `core` | `post_admin_users_id_revoke` | — | ✓ | — | — | — | `Idempotency-Key` |
| `core` | `get_admin_roles` | ✓ | — | — | — | ✓ | Returns strong `ETag` |
| `core` | `post_admin_roles` | ✓ | — | — | — | — | `201` + `Idempotency-Key` |
| `core` | `put_admin_roles_id` | ✓ | — | — | — | — | Internal `version` check (`D-13`) |
| `core` | `get_admin_settings` | ✓ | — | — | — | ✓ | Returns strong `ETag` |
| `core` | `post_admin_settings_key` | ✓ | — | — | — | — | `MFA` + `If-Match` + `Idempotency-Key` + allowlist |
| `core` | `get_admin_audit` | — | — | ✓ | ✓ | ✓ | — |
| `core` | `get_admin_notifications` | ✓ | ✓ | — | — | ✓ | — |
| `ops` | `get_admin_ops_health` | ✓ | ✓ | — | — | ✓ | — |
| `ops` | `get_admin_ops_metrics` | ✓ | — | — | — | ✓ | — |
| `ops` | `get_admin_jobs` | ✓ | ✓ | — | — | ✓ | `limit` clamped `1..100` (`D-04`) |
| `ops` | `get_admin_flags` | ✓ | — | — | — | ✓ | — |
| `ops` | `put_admin_flags_key` | ✓ | — | — | — | — | `body.version` + `Idempotency-Key` (`D-13`) |
| `billing` | `get_admin_payments` | — | ✓ | ✓ | ✓ | ✓ | — |
| `billing` | `get_admin_payments_id` | — | ✓ | ✓ | ✓ | ✓ | — |
| `billing` | `post_admin_payments_id_reconcile` | — | — | ✓ | — | — | `Idempotency-Key` |
| `billing` | `post_admin_payments_id_refunds` | — | — | ✓ | — | — | `MFA` + `Idempotency-Key` |
| `billing` | `get_admin_refunds` | — | ✓ | ✓ | ✓ | ✓ | — |
| `billing` | `post_admin_refunds_id_decision` | — | — | — | ✓ | — | `MFA` + `Idempotency-Key` + `requester != approver` |
| `bridge` | `get_admin_connections` | ✓ | — | — | ✓ | ✓ | Optional V4.1 `cursor`/`limit` |
| `bridge` | `post_admin_connections` | ✓ | — | — | — | — | `Idempotency-Key` |
| `bridge` | `post_admin_connections_id_accept` | — | — | — | ✓ | — | `MFA` + `Idempotency-Key` + `requester != approver` |
| `bridge` | `delete_admin_connections_id` | ✓ | — | — | — | — | — |
| `ai` | `post_admin_ai_runs` | ✓ | — | — | — | — | `202` + `Idempotency-Key` + 4-value `task` enum |
| `ai` | `get_admin_ai_runs_id` | ✓ | ✓ | — | — | ✓ | — |
| `ai` | `get_admin_ai_usage` | ✓ | — | ✓ | — | ✓ | — |
| `ai` | `get_admin_ai_proposals` | ✓ | — | — | ✓ | ✓ | Optional V4.1 `cursor`/`limit` |
| `ai` | `get_admin_ai_proposals_id` | ✓ | — | — | ✓ | ✓ | — |
| `ai` | `post_admin_ai_proposals_id_decision` | — | — | — | ✓ | — | `MFA` + `Idempotency-Key` + digest + `requester != approver` |
| `realtime` | `admin_stream_ticket` | ✓ | ✓ | ✓ | ✓ | ✓ | `201` (untagged in V4.0, tagged `realtime` in V4.1) |

## 3. V4.1 Additive Storage Admin Permissions (`6`)

These permissions ship in `storage` V4.1a (`platform/src/storage/manifest.py`) and are assigned explicitly via custom roles / admin RBAC (not bundled into default V4.0 5-role constants):

| Permission (`operationId`) | Method & Path | Special Gate |
|---|---|---|
| `get_admin_files` | `GET /api/v1/admin/files` | Cursor pagination (`limit <= 100`) |
| `get_admin_files_quarantine` | `GET /api/v1/admin/files/quarantine` | Filter `quarantined` / `scan_failed` |
| `post_admin_files_id_quarantine_decision` | `POST /api/v1/admin/files/{id}/quarantine/decision` | `Idempotency-Key`; release requires fresh re-scan pass |
| `get_admin_storage_quotas` | `GET /api/v1/admin/storage/quotas` | Returns strong `ETag` |
| `put_admin_storage_quotas_scope_id` | `PUT /api/v1/admin/storage/quotas/{scope_id}` | `If-Match` + `Idempotency-Key` |
| `get_admin_storage_usage` | `GET /api/v1/admin/storage/usage` | Aggregate usage summary |

## 4. Service-to-Service Permissions (`x-access: service`)

### V4.0 Baseline (`4`)

| Permission (`operationId`) | Module | Method & Path | Auth |
|---|---|---|---|
| `post_internal_intents` | `billing` | `POST /api/v1/internal/intents` | Service JWT + `Idempotency-Key` |
| `post_internal_notifications` | `notifications` | `POST /api/v1/internal/notifications` | Service JWT + `Idempotency-Key` |
| `get_bridge_tools` | `bridge` | `GET /api/v1/bridge/tools` | Service JWT + active grant |
| `post_bridge_invoke` | `bridge` | `POST /api/v1/bridge/invoke` | Service JWT + active grant + `Idempotency-Key` |

### V4.1 Additive Storage Service Routes (`3`)

| Permission (`operationId`) | Scope (`x-scope`) | Method & Path | Auth |
|---|---|---|---|
| `post_internal_files_from_artifact` | `files:write` | `POST /api/v1/internal/files/from-artifact` | Service JWT + `Idempotency-Key` (`201`) |
| `post_internal_files_id_download_url` | `files:read` | `POST /api/v1/internal/files/{id}/download-url` | Service JWT + `Idempotency-Key` |
| `get_internal_files_id_metadata` | `files:read` | `GET /api/v1/internal/files/{id}/metadata` | Service JWT |

## 5. MCP Read-Only OAuth 2.1 Scopes (`10`, `docs/contracts/MCP.json`)

Every tool requires **both** its exact `read:{operationId}` scope on the OAuth 2.1 PKCE token (`aud=mcp`) **and** matching principal tier (`is_admin=true` for admin-tier tools — defense in depth).

| MCP Tool Name | Required OAuth Scope | Tier | Mapped OpenAPI Operation | Notes |
|---|---|---|---|---|
| `get_config` | `read:get_config` | `public` | `GET /config` | Safe public config only |
| `get_payments_providers` | `read:get_payments_providers` | `public` | `GET /payments/providers` | Enabled gateway descriptors |
| `get_ai_usage` | `read:get_ai_usage` | `user` | `GET /ai/usage` | Caller's usage only |
| `get_admin_ai_usage` | `read:get_admin_ai_usage` | `admin` | `GET /admin/ai/usage` | Requires `is_admin=true` |
| `get_admin_ops_health` | `read:get_admin_ops_health` | `admin` | `GET /admin/ops/health` | Requires `is_admin=true` |
| `get_admin_ops_metrics` | `read:get_admin_ops_metrics` | `admin` | `GET /admin/ops/metrics` | Requires `is_admin=true` |
| `get_intents_id_status` | `read:get_intents_id_status` | `user` | `GET /intents/{id}/status` | Strips `redirect_url`, masks `reference` |
| `get_admin_jobs` | `read:get_admin_jobs` | `admin` | `GET /admin/jobs` | `limit` silently clamped to `<= 100` |
| `get_admin_flags` | `read:get_admin_flags` | `admin` | `GET /admin/flags` | Requires `is_admin=true` |
| `post_knowledge_search` | `read:post_knowledge_search` | `user` | `POST /knowledge/search` | Injects fresh UUID4 `Idempotency-Key`; `limit <= 5` |

## 6. Non-Permission Access Tiers Summary (V4.0)

- **`public` (19 ops):** health probes, `/config`, `/payments/providers`, `/payments/callback/{provider}`, login/register/OTP/password-reset/native auth.
- **`cookie` (4 ops):** `/auth/refresh`, `/auth/logout`, `/admin/auth/refresh`, `/admin/auth/logout` — require `__Host-rt` or `__Host-admin-rt` **plus** `X-CSRF-Token`.
- **`read` (2 ops):** `/auth/csrf`, `/admin/auth/csrf` — require matching refresh cookie only (read-only CSRF issuance).
- **`admin-session` (1 op):** `GET /admin/me` — valid admin access JWT (`aud={app_id}-admin`).
- **`user` (20 ops):** client Bearer JWT (`aud={app_id}`) scoped strictly to `principal.user_id`.
