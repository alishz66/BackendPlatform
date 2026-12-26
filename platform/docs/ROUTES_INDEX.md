# Routes Index — Backend Core Platform (V4.0 Strict + V4.1 Additive)

Base server prefix: `/api/v1` (except `/mcp` Streamable HTTP endpoint).

- **V4.0 Strict Baseline:** 82 paths, **85 operations**, 43 schemas (42 `additionalProperties: false` + `StreamTicket` exception), 5 `securitySchemes`, 25 `Idempotency-Key`, 1 `If-Match`, 39 `x-permission == operationId` (35 admin + 4 service).
- **V4.1 Additive Extensions:** **34 additional HTTP operations** (`storage` V4.1a: 21, `storage` V4.1b: 12, `knowledge`: 1) + **2 WebSocket endpoints** + **1 MCP endpoint**.

## V4.0 Strict Operations by Module (85)

### `ai` (10 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/admin/ai/proposals` | `get_admin_ai_proposals` | `admin` | `get_admin_ai_proposals` | `200` | `—` | ai |
| `GET` | `/api/v1/admin/ai/proposals/{id}` | `get_admin_ai_proposals_id` | `admin` | `get_admin_ai_proposals_id` | `200` | `—` | ai |
| `POST` | `/api/v1/admin/ai/proposals/{id}/decision` | `post_admin_ai_proposals_id_decision` | `admin` | `post_admin_ai_proposals_id_decision` | `200` | `Idempotency-Key` | ai |
| `POST` | `/api/v1/admin/ai/runs` | `post_admin_ai_runs` | `admin` | `post_admin_ai_runs` | `202` | `Idempotency-Key` | ai |
| `GET` | `/api/v1/admin/ai/runs/{id}` | `get_admin_ai_runs_id` | `admin` | `get_admin_ai_runs_id` | `200` | `—` | ai |
| `GET` | `/api/v1/admin/ai/usage` | `get_admin_ai_usage` | `admin` | `get_admin_ai_usage` | `200` | `—` | ai |
| `POST` | `/api/v1/ai/runs` | `post_ai_runs` | `user` | `—` | `202` | `Idempotency-Key` | ai |
| `GET` | `/api/v1/ai/runs/{id}` | `get_ai_runs_id` | `user` | `—` | `200` | `—` | ai |
| `POST` | `/api/v1/ai/runs/{id}/cancel` | `post_ai_runs_id_cancel` | `user` | `—` | `200` | `Idempotency-Key` | ai |
| `GET` | `/api/v1/ai/usage` | `get_ai_usage` | `user` | `—` | `200` | `—` | ai |

### `billing` (11 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/admin/payments` | `get_admin_payments` | `admin` | `get_admin_payments` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/payments/{id}` | `get_admin_payments_id` | `admin` | `get_admin_payments_id` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/payments/{id}/reconcile` | `post_admin_payments_id_reconcile` | `admin` | `post_admin_payments_id_reconcile` | `200` | `Idempotency-Key` | panel |
| `POST` | `/api/v1/admin/payments/{id}/refunds` | `post_admin_payments_id_refunds` | `admin` | `post_admin_payments_id_refunds` | `200` | `Idempotency-Key` | panel |
| `GET` | `/api/v1/admin/refunds` | `get_admin_refunds` | `admin` | `get_admin_refunds` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/refunds/{id}/decision` | `post_admin_refunds_id_decision` | `admin` | `post_admin_refunds_id_decision` | `200` | `Idempotency-Key` | panel |
| `POST` | `/api/v1/intents/{id}/payments` | `post_intents_id_payments` | `user` | `—` | `200` | `Idempotency-Key` | billing |
| `GET` | `/api/v1/intents/{id}/status` | `get_intents_id_status` | `user` | `—` | `200` | `—` | billing |
| `POST` | `/api/v1/internal/intents` | `post_internal_intents` | `service` | `post_internal_intents` | `200` | `Idempotency-Key` | billing |
| `GET` | `/api/v1/payments/callback/{provider}` | `get_payments_callback_provider` | `public` | `—` | `303` | `—` | core |
| `GET` | `/api/v1/payments/providers` | `get_payments_providers` | `public` | `—` | `200` | `—` | core |

### `bridge` (6 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/admin/connections` | `get_admin_connections` | `admin` | `get_admin_connections` | `200` | `—` | bridge |
| `POST` | `/api/v1/admin/connections` | `post_admin_connections` | `admin` | `post_admin_connections` | `200` | `Idempotency-Key` | bridge |
| `DELETE` | `/api/v1/admin/connections/{id}` | `delete_admin_connections_id` | `admin` | `delete_admin_connections_id` | `200` | `—` | bridge |
| `POST` | `/api/v1/admin/connections/{id}/accept` | `post_admin_connections_id_accept` | `admin` | `post_admin_connections_id_accept` | `200` | `Idempotency-Key` | bridge |
| `POST` | `/api/v1/bridge/invoke` | `post_bridge_invoke` | `service` | `post_bridge_invoke` | `200` | `Idempotency-Key` | bridge |
| `GET` | `/api/v1/bridge/tools` | `get_bridge_tools` | `service` | `get_bridge_tools` | `200` | `—` | bridge |

### `core` (43 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/admin/audit` | `get_admin_audit` | `admin` | `get_admin_audit` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/auth/csrf` | `panel_get_auth_csrf` | `read` | `—` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/auth/login` | `post_admin_auth_login` | `public` | `—` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/auth/logout` | `panel_post_auth_logout` | `cookie` | `—` | `204` | `—` | panel |
| `POST` | `/api/v1/admin/auth/mfa` | `post_admin_auth_mfa` | `public` | `—` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/auth/refresh` | `panel_post_auth_refresh` | `cookie` | `—` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/dashboard` | `get_admin_dashboard` | `admin` | `get_admin_dashboard` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/me` | `get_admin_me` | `admin-session` | `—` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/notifications` | `get_admin_notifications` | `admin` | `get_admin_notifications` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/roles` | `get_admin_roles` | `admin` | `get_admin_roles` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/roles` | `post_admin_roles` | `admin` | `post_admin_roles` | `201` | `Idempotency-Key` | panel |
| `PUT` | `/api/v1/admin/roles/{id}` | `put_admin_roles_id` | `admin` | `put_admin_roles_id` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/settings` | `get_admin_settings` | `admin` | `get_admin_settings` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/settings/{key}` | `post_admin_settings_key` | `admin` | `post_admin_settings_key` | `200` | `Idempotency-Key, If-Match` | panel |
| `GET` | `/api/v1/admin/users` | `get_admin_users` | `admin` | `get_admin_users` | `200` | `—` | panel |
| `GET` | `/api/v1/admin/users/{id}` | `get_admin_users_id` | `admin` | `get_admin_users_id` | `200` | `—` | panel |
| `POST` | `/api/v1/admin/users/{id}/revoke` | `post_admin_users_id_revoke` | `admin` | `post_admin_users_id_revoke` | `200` | `Idempotency-Key` | panel |
| `POST` | `/api/v1/admin/users/{id}/roles` | `post_admin_users_id_roles` | `admin` | `post_admin_users_id_roles` | `200` | `Idempotency-Key` | panel |
| `POST` | `/api/v1/admin/users/{id}/status` | `post_admin_users_id_status` | `admin` | `post_admin_users_id_status` | `200` | `Idempotency-Key` | panel |
| `GET` | `/api/v1/auth/csrf` | `get_auth_csrf` | `read` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/email/verify` | `post_auth_email_verify` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/login` | `post_auth_login` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/logout` | `post_auth_logout` | `cookie` | `—` | `204` | `—` | core |
| `POST` | `/api/v1/auth/logout-all` | `post_auth_logout_all` | `user` | `—` | `204` | `—` | core |
| `POST` | `/api/v1/auth/native/login` | `post_auth_native_login` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/native/logout` | `post_auth_native_logout` | `public` | `—` | `204` | `—` | core |
| `POST` | `/api/v1/auth/native/otp/verify` | `post_auth_native_otp_verify` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/native/refresh` | `post_auth_native_refresh` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/otp/request` | `post_auth_otp_request` | `public` | `—` | `202` | `—` | core |
| `POST` | `/api/v1/auth/otp/reset-proof` | `post_auth_otp_reset_proof` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/otp/verify` | `post_auth_otp_verify` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/password/change` | `post_auth_password_change` | `user` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/password/forgot` | `post_auth_password_forgot` | `public` | `—` | `202` | `—` | core |
| `POST` | `/api/v1/auth/password/reset` | `post_auth_password_reset` | `public` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/reauth` | `post_auth_reauth` | `user` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/refresh` | `post_auth_refresh` | `cookie` | `—` | `200` | `—` | core |
| `POST` | `/api/v1/auth/register` | `post_auth_register` | `public` | `—` | `202` | `—` | core |
| `GET` | `/api/v1/auth/sessions` | `get_auth_sessions` | `user` | `—` | `200` | `—` | core |
| `DELETE` | `/api/v1/auth/sessions/{sid}` | `delete_auth_sessions_sid` | `user` | `—` | `204` | `—` | core |
| `GET` | `/api/v1/config` | `get_config` | `public` | `—` | `200` | `—` | core |
| `GET` | `/api/v1/health/live` | `get_health_live` | `public` | `—` | `200` | `—` | core |
| `GET` | `/api/v1/health/ready` | `get_health_ready` | `public` | `—` | `200` | `—` | core |
| `GET` | `/api/v1/me` | `get_me` | `user` | `—` | `200` | `—` | core |

### `knowledge` (3 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `POST` | `/api/v1/knowledge/documents` | `post_knowledge_documents` | `user` | `—` | `200` | `Idempotency-Key` | knowledge |
| `DELETE` | `/api/v1/knowledge/documents/{id}` | `delete_knowledge_documents_id` | `user` | `—` | `200` | `Idempotency-Key` | knowledge |
| `POST` | `/api/v1/knowledge/search` | `post_knowledge_search` | `user` | `—` | `200` | `Idempotency-Key` | knowledge |

### `notifications` (1 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `POST` | `/api/v1/internal/notifications` | `post_internal_notifications` | `service` | `post_internal_notifications` | `200` | `Idempotency-Key` | notifications |

### `ops` (5 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/admin/flags` | `get_admin_flags` | `admin` | `get_admin_flags` | `200` | `—` | ops |
| `PUT` | `/api/v1/admin/flags/{key}` | `put_admin_flags_key` | `admin` | `put_admin_flags_key` | `200` | `Idempotency-Key` | ops |
| `GET` | `/api/v1/admin/jobs` | `get_admin_jobs` | `admin` | `get_admin_jobs` | `200` | `—` | ops |
| `GET` | `/api/v1/admin/ops/health` | `get_admin_ops_health` | `admin` | `get_admin_ops_health` | `200` | `—` | ops |
| `GET` | `/api/v1/admin/ops/metrics` | `get_admin_ops_metrics` | `admin` | `get_admin_ops_metrics` | `200` | `—` | ops |

### `realtime` (2 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `POST` | `/api/v1/admin/realtime/tickets` | `admin_stream_ticket` | `admin` | `admin_stream_ticket` | `201` | `—` | *(untagged in V4.0)* |
| `POST` | `/api/v1/realtime/tickets` | `stream_ticket` | `user` | `—` | `201` | `—` | *(untagged in V4.0)* |

### `storage` (4 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Tags |
|---|---|---|---|---|---|---|---|
| `POST` | `/api/v1/files/upload-url` | `post_files_upload_url` | `user` | `—` | `200` | `Idempotency-Key` | storage |
| `GET` | `/api/v1/files/{id}` | `get_files_id` | `user` | `—` | `200` | `—` | storage |
| `DELETE` | `/api/v1/files/{id}` | `delete_files_id` | `user` | `—` | `200` | `Idempotency-Key` | storage |
| `POST` | `/api/v1/files/{id}/confirm` | `post_files_id_confirm` | `user` | `—` | `200` | `Idempotency-Key` | storage |

## V4.1 Additive Operations by Module (34)

### `knowledge` V4.1 (1 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Notes |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/knowledge/documents` | `get_knowledge_documents` | `user` | `—` | `200` | `—` | V4.1 additive |

### `storage` V4.1 (33 ops)

| Method | Path | `operationId` | `x-access` | `x-permission` | Status | Required Headers | Notes |
|---|---|---|---|---|---|---|---|
| `GET` | `/api/v1/admin/files` | `get_admin_files` | `admin` | `get_admin_files` | `200` | `—` | V4.1 additive |
| `GET` | `/api/v1/admin/files/quarantine` | `get_admin_files_quarantine` | `admin` | `get_admin_files_quarantine` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/admin/files/{id}/quarantine/decision` | `post_admin_files_id_quarantine_decision` | `admin` | `post_admin_files_id_quarantine_decision` | `200` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/admin/storage/quotas` | `get_admin_storage_quotas` | `admin` | `get_admin_storage_quotas` | `200` | `—` | V4.1 additive |
| `PUT` | `/api/v1/admin/storage/quotas/{scope_id}` | `put_admin_storage_quotas_scope_id` | `admin` | `put_admin_storage_quotas_scope_id` | `200` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/admin/storage/usage` | `get_admin_storage_usage` | `admin` | `get_admin_storage_usage` | `200` | `—` | V4.1 additive |
| `GET` | `/api/v1/files` | `get_files` | `user` | `—` | `200` | `—` | V4.1 additive |
| `GET` | `/api/v1/files/folders` | `get_files_folders` | `user` | `—` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/files/folders` | `post_files_folders` | `user` | `—` | `201` | `Idempotency-Key` | V4.1 additive |
| `PATCH` | `/api/v1/files/folders/{id}` | `patch_files_folders_id` | `user` | `—` | `200` | `—` | V4.1 additive |
| `DELETE` | `/api/v1/files/folders/{id}` | `delete_files_folders_id` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `POST` | `/api/v1/files/local-upload/{token}` | `post_files_local_upload_token` | `public` | `—` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/files/multipart/initiate` | `post_files_multipart_initiate` | `user` | `—` | `201` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/files/quota` | `get_files_quota` | `user` | `—` | `200` | `—` | V4.1 additive |
| `GET` | `/api/v1/files/shares/{token}` | `get_files_shares_token` | `public` | `—` | `200` | `—` | V4.1 additive |
| `PATCH` | `/api/v1/files/{id}` | `patch_files_id` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/confirm-async` | `post_files_id_confirm_async` | `user` | `—` | `202` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/files/{id}/content` | `get_files_id_content` | `user` | `—` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/download-url` | `post_files_id_download_url` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/files/{id}/metadata` | `get_files_id_metadata` | `user` | `—` | `200, 304` | `—` | V4.1 additive |
| `DELETE` | `/api/v1/files/{id}/multipart` | `delete_files_id_multipart` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/multipart/complete` | `post_files_id_multipart_complete` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/files/{id}/preview` | `get_files_id_preview` | `user` | `—` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/purge` | `post_files_id_purge` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/restore` | `post_files_id_restore` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/files/{id}/shares` | `get_files_id_shares` | `user` | `—` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/shares` | `post_files_id_shares` | `user` | `—` | `201` | `Idempotency-Key` | V4.1 additive |
| `DELETE` | `/api/v1/files/{id}/shares/{share_id}` | `delete_files_id_shares_share_id` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `GET` | `/api/v1/files/{id}/versions` | `get_files_id_versions` | `user` | `—` | `200` | `—` | V4.1 additive |
| `POST` | `/api/v1/files/{id}/versions/{ver}/restore` | `post_files_id_versions_ver_restore` | `user` | `—` | `200` | `Idempotency-Key` | V4.1 additive |
| `POST` | `/api/v1/internal/files/from-artifact` | `post_internal_files_from_artifact` | `service` | `post_internal_files_from_artifact` | `201` | `Idempotency-Key` | scope `files:write` |
| `POST` | `/api/v1/internal/files/{id}/download-url` | `post_internal_files_id_download_url` | `service` | `post_internal_files_id_download_url` | `200` | `Idempotency-Key` | scope `files:read` |
| `GET` | `/api/v1/internal/files/{id}/metadata` | `get_internal_files_id_metadata` | `service` | `get_internal_files_id_metadata` | `200` | `—` | scope `files:read` |

## Non-HTTP / Protocol Endpoints

| Protocol | Path | Auth | Notes |
|---|---|---|---|
| `WSS` | `/api/v1/realtime/ws` | First-frame `auth` ticket (`stream_ticket`) | User events; query-string tokens banned; close codes `4401`/`4403`/`4408` |
| `WSS` | `/api/v1/admin/realtime/ws` | First-frame `auth` ticket (`admin_stream_ticket`) | Admin events; requires `Origin` allowlist unless `X-Client-Mode: native` |
| `POST` | `/mcp` | OAuth 2.1 Bearer + `Origin` allowlist | Streamable HTTP JSON-RPC 2.0; 10 read-only `read:{operationId}` tools |

## V4.1 Behavioral Hardening Summary

- **D-03:** `stream_ticket` and `admin_stream_ticket` tagged `realtime` in `openapi_v41_additive.json`.
- **D-04:** `GET /admin/jobs?limit=` capped at `100` (was `999`); `POST /knowledge/search` `limit` capped at `5` (was `999`).
- **D-06:** `POST /ai/runs` and `POST /admin/ai/runs` enforce 4-value `task` enum (`summarize`, `explain_metrics`, `search_knowledge`, `draft_report`).
- **D-13:** `PUT /admin/roles/{id}` preserves V4.0 shape while internally checking `version`; V4.1+ mutating routes standardize on `If-Match`.
- **D-14:** `DELETE /files/{id}` is strictly soft-delete (no `?permanent=true`); permanent removal uses `POST /files/{id}/purge`. `Intent.amount` tightened to `>= 1` IRR.
- **HITL A4:** `Refund.status` adds `manual_required` for NextPay refunds older than 20 minutes.
- **Review Finding #1:** `POST /files/upload-url` `size` tightened to `>= 1`.
- **Review Finding #4:** Optional `cursor`/`limit` query parameters documented on `GET /admin/ai/proposals` and `GET /admin/connections`.
