# Error Catalog — Backend Core Platform

All HTTP errors use the strict `Error` schema (`additionalProperties: false`) with correlation header `X-Request-Id` and zero stack traces or secret leakage:

```json
{
  "code": "VALIDATION_ERROR",
  "message": "Request validation failed.",
  "request_id": "req-01j9example",
  "retry_after": 60,
  "fields": [{ "field": "amount", "message": "Input should be greater than or equal to 1" }]
}
```

## Generic HTTP & Platform Errors

| Code | HTTP | Meaning | Client Recovery Action |
|---|---|---|---|
| `BAD_REQUEST` | `400` | Malformed request or duplicate JSON keys | Fix payload syntax before retrying. |
| `UNAUTHORIZED` | `401` | Missing, expired, or invalid token/cookie | Refresh token once (single-flight mutex); if still `401`, redirect to login. |
| `FORBIDDEN` | `403` | Authenticated principal lacks required permission/scope | Do not retry automatically; hide unauthorized action or prompt for elevated role. |
| `NOT_FOUND` | `404` | Resource missing or outside caller ownership/app scope | Refresh list view; do not probe sequential IDs. |
| `METHOD_NOT_ALLOWED` | `405` | Unsupported HTTP verb on route | Verify method against `ROUTES_INDEX.md`. |
| `CONFLICT` | `409` | Generic resource state conflict | Re-fetch latest resource state and re-apply user intent. |
| `PRECONDITION_FAILED` | `412` | Stale `If-Match` `ETag` version | Re-fetch resource, merge changes, retry with new `ETag`. |
| `PAYLOAD_TOO_LARGE` | `413` | Body exceeds `MAX_BODY_BYTES` (1 MiB) | Use presigned upload URL for files instead of sending bytes through API. |
| `VALIDATION_ERROR` | `422` | Schema or domain validation error (`fields` populated) | Display per-field validation messages without automatic retry. |
| `LOCKED` | `423` | Resource locked (e.g., quarantined/unscanned file) | Show pending/blocked state; poll or await WS status event. |
| `PRECONDITION_REQUIRED` | `428` | Missing required `If-Match` header | Fetch resource first to obtain strong `ETag: "{version}"`, then resend. |
| `RATE_LIMITED` | `429` | Per-IP/principal/action rate limit exceeded | Wait `Retry-After` seconds with exponential jitter before retrying. |
| `INTERNAL_ERROR` | `500` | Unexpected server error | Show generic error with `request_id` for support; retry safe reads with backoff. |
| `SERVICE_UNAVAILABLE` | `503` | Required dependency unavailable (e.g., Redis Control) | Retry with jittered backoff; do not clear client session cookies on `503`. |
| `NOT_READY` | `503` | `/health/ready` dependency probe failing | Keep instance out of load balancer pool until healthy. |
| `STARTUP_ERROR` / `CONFIG_ERROR` / `SECRET_CONFLICT` / `PRODUCTION_GUARDRAIL_VIOLATION` | `500` | Boot-time config/secret/module DAG failure | Operator fix required (never returned after healthy startup). |

## Security, CORS, CSRF & Idempotency

| Code | HTTP | Meaning | Client Recovery Action |
|---|---|---|---|
| `CORS_ORIGIN_FORBIDDEN` | `403` | `Origin` not in exact `WEB_ORIGINS` / `ADMIN_ORIGINS` / `WS_ALLOWED_ORIGINS` | Configure exact HTTPS origin (no wildcard/reflection). |
| `CSRF_INVALID` | `403` | Missing/invalid session-bound `X-CSRF-Token` | Call `GET /auth/csrf` (or `/admin/auth/csrf`) and retry cookie mutation once. |
| `INVALID_IDEMPOTENCY_KEY` | `422` | Blank or malformed `Idempotency-Key` | Generate a fresh UUIDv4 per logical mutation. |
| `IDEMPOTENCY_CONFLICT` | `409` | Same `Idempotency-Key` reused with a different request body | Mint a new key for a genuinely different operation; do not mutate payload on retry. |
| `IDEMPOTENCY_IN_PROGRESS` | `409` | Duplicate mutation with same key still executing (`SC-12`) | Wait briefly and retry with the **same** key to retrieve cached result. |
| `INVALID_CURSOR` / `INVALID_LIMIT` | `422` | Corrupt cursor token or out-of-range `limit` | Reset pagination to first page (`cursor=null`, `limit <= 100`). |
| `SSRF_BLOCKED` | `403`/`422` | Outbound URL targets private/loopback/link-local/metadata IP | Use approved public HTTPS target only. |
| `ENCRYPTION_NOT_CONFIGURED` | `503` | Field encryption master key missing | Operator must supply `ENCRYPTION_MASTER_KEY_FILE`. |

## Identity, Auth, OTP, MFA & Sessions

| Code | HTTP | Meaning | Client Recovery Action |
|---|---|---|---|
| `INVALID_CREDENTIALS` | `401` | Wrong email/mobile or password (constant-time) | Prompt user to re-enter credentials. |
| `TOKEN_EXPIRED` | `401` | Access JWT past `exp` | Execute single-flight refresh flow. |
| `TOKEN_INVALID` | `401` | Bad signature, issuer, or audience (`{app_id}` vs `{app_id}-admin`) | Clear local access token; prompt sign-in. |
| `REFRESH_REUSED` | `401` | Revoked/rotated refresh token replayed — **entire family revoked** | Immediately force sign-out and clear local auth state. |
| `SESSION_REVOKED` | `401` | Session revoked by user/admin/password reset | Clear tokens/cookies and redirect to login. |
| `REAUTH_REQUIRED` | `403` | Sensitive action requires fresh `reauth_token` | Call `POST /auth/reauth`, then replay action. |
| `MFA_REQUIRED` / `MFA_INVALID` | `401`/`403` | Missing/invalid TOTP code or replayed time-step (RFC 6238) | Wait for next 30-second TOTP step and re-submit. |
| `OTP_INVALID` / `INVALID` | `422`/`401` | Wrong OTP code (attempt counter incremented) | Let user re-enter code within remaining TTL/attempts. |
| `OTP_EXHAUSTED` | `429` | Max OTP verify attempts reached | Request a new OTP after cooldown expires. |
| `OTP_DELIVERY_FAILED` | `503` | SMS.ir / SMTP OTP dispatch failed | Retry after cooldown or switch channel if supported. |

## Administration, RBAC, Settings & Ops

| Code | HTTP | Meaning | Client Recovery Action |
|---|---|---|---|
| `INVALID_PERMISSION` / `INVALID_ROLE_ID` | `422` | Unknown `x-permission` or malformed role ID | Pick valid permissions from `PERMISSION_MATRIX.md`. |
| `ROLE_NAME_CONFLICT` | `409` | Role name already exists | Choose a distinct role name or update existing role. |
| `ROLE_VERSION_CONFLICT` | `409` | Concurrent `PUT /admin/roles/{id}` update (`D-13`) | Re-fetch `GET /admin/roles`, reconcile diff, resubmit. |
| `SELF_PROMOTION_FORBIDDEN` | `403` | Admin attempted to grant self elevated permissions/roles | Require another authorized admin with MFA. |
| `SETTING_KEY_FORBIDDEN` | `403` | Attempted to edit secret/protected key (`DEBUG`, secrets) | Protected keys are env/secret-file only. |
| `FLAG_VERSION_CONFLICT` | `409` | Stale `body.version` in `PUT /admin/flags/{key}` | Re-fetch `GET /admin/flags` and retry with latest `version`. |
| `INVALID_FLAG_KEY` | `422` | Malformed feature flag key | Use lowercase alphanumeric/dot/underscore key. |
| `DLQ_RETRY_UNAVAILABLE` | `409`/`503` | Job DLQ retry unavailable or unsupported | Inspect job state in `/admin/jobs` and alert ops. |

## Storage / File Manager (V4.0 + V4.1a + V4.1b)

| Code | HTTP | Meaning | Client Recovery Action |
|---|---|---|---|
| `UPLOAD_NOT_FOUND` / `UPLOAD_EXPIRED` | `404`/`410` | Upload ID missing or presigned URL expired | Call `POST /files/upload-url` again for a fresh upload session. |
| `INVALID_FILE_CONTENT` / `INVALID_FILE_STATE` | `422`/`409` | Magic bytes mismatch or invalid lifecycle transition | Verify file content matches declared `content_type`; re-upload. |
| `SIZE_MISMATCH` | `422` | Uploaded byte sum != declared `size` (object purged) | Re-initiate upload with exact byte length. |
| `SYNC_AV_SIZE_LIMIT_EXCEEDED` | `422` | File exceeds `SYNC_AV_MAX_BYTES` (25 MiB) for sync `confirm` | Use additive `POST /files/{id}/confirm-async` (`202`). |
| `FILE_NOT_READY` / `FILE_NOT_CLEAN` | `409`/`423` | AV scan pending or not `clean` | Poll metadata or await `file.scanned` WS event before download/RAG. |
| `FILE_QUARANTINED` / `FILE_SCAN_FAILED` / `RESCAN_FAILED` | `423`/`503` | Malware detected or ClamAV scan failed | Block download/preview; escalate to admin quarantine queue. |
| `FILE_DELETED` / `FILE_NOT_DELETED` / `FILE_NOT_TRASHED` | `404`/`409` | Invalid operation relative to trash/active state | Soft-delete before `purge`; restore only trashed items. |
| `CONCURRENT_STATE_CHANGE` / `ETAG_MISMATCH` | `409`/`412` | Concurrent upload/multipart/GC or stale `ETag` | Re-fetch `/files/{id}/metadata` and retry with fresh `ETag`. |
| `QUOTA_EXCEEDED` / `QUOTA_NOT_FOUND` | `413`/`403`/`404` | `used + reserved + size > hard_limit_bytes` | Free trashed/versioned files or request admin quota increase. |
| `FOLDER_EXISTS` / `FOLDER_CYCLE` | `409`/`422` | Duplicate folder name or moving folder into descendant | Pick unique name or valid non-descendant parent. |
| `INVALID_METADATA_KEY` / `RANGE_NOT_SATISFIABLE` | `422`/`416` | Disallowed metadata key or invalid `Range` header | Fix metadata keys; respect `Content-Range: bytes */total`. |
| `INVALID_PART_SIZE` / `DUPLICATE_PART` / `TOO_MANY_PARTS` | `422` | Multipart chunk size `< 5 MiB` (except final), dup part, or limit hit | Split file into sequential `>= 5 MiB` parts with unique part numbers. |
| `RETENTION_ACTIVE` | `409` | Object under retention lock cannot be purged | Wait until retention window expires. |
| `UNSAFE_INLINE_DISPOSITION` | `403`/`422` | Active HTML/SVG/JS disallowed for inline rendering | Download as `attachment` only (`nosniff`). |
| `SHARE_NOT_FOUND` / `SHARE_REVOKED` / `SHARE_EXPIRED` / `SHARE_DOWNLOAD_LIMIT_EXCEEDED` | `404`/`410`/`429` | Public/user share link invalid, revoked, or exhausted | Request a new share link from owner. |
| `PREVIEW_NOT_FOUND` / `PREVIEW_NOT_READY` | `404`/`409` | Derivative not generated yet | Retry after derivative worker finishes or fetch original content. |
| `VERSION_NOT_FOUND` / `VERSION_NOT_CLEAN` | `404`/`423` | Target file version missing or not `clean` | List `/files/{id}/versions` and select a `clean` version. |
| `ARTIFACT_WRITE_UNSUPPORTED` / `STORAGE_UNAVAILABLE` | `501`/`503` | Internal artifact write unsupported or S3/disk unavailable | Retry transient `503` with backoff. |

## Billing, Payments & Refunds

| Code | HTTP | Meaning | Client Recovery Action |
|---|---|---|---|
| `PROVIDER_NOT_ENABLED` | `422`/`404` | Gateway disabled in deployment config | Query `GET /payments/providers` before initiating payment. |
| `INTENT_ALREADY_PAID` / `INTENT_EXPIRED` / `INTENT_REFERENCE_CONFLICT` | `409`/`410` | Duplicate pay attempt, expired intent, or mismatched reference | Re-read `GET /intents/{id}/status`; never create duplicate charges. |
| `DUPLICATE_PROVIDER_TOKEN` | `409` | Gateway token already recorded | Abort retry and rely on server-side reconciliation. |
| `PAYMENT_PROVIDER_ERROR` / `PROVIDER_CIRCUIT_OPEN` | `502`/`503` | Upstream gateway failure or circuit breaker open | Retry later or offer alternate enabled provider. |
| `VERIFY_DEADLINE_EXCEEDED` | `409` | NextPay 10-minute verification window expired | Do not retry verify; route to manual reconciliation/refund flow. |
| `PAYMENT_NOT_REFUNDABLE` / `REFUND_EXCEEDS_PAID` / `REFUND_INVALID_STATE` | `409`/`422` | Payment unpaid or total pending+completed refunds exceed paid amount | Inspect `GET /admin/payments/{id}` and remaining refundable balance. |
| `REFUND_UNKNOWN_NO_RETRY` | `409` | Refund in `unknown` state (`SC-11`) — blind retry banned | Escalate to Finance ops (`manual_required` queue per HITL A4). |
| `SELF_APPROVAL_FORBIDDEN` | `403` | Requester attempted to approve own refund or AI proposal | Require distinct `approver` admin with MFA. |

## Notifications, Realtime, Bridge, AI, Knowledge & MCP

| Code | HTTP / WS | Meaning | Client Recovery Action |
|---|---|---|---|
| `CHANNEL_DISABLED` / `UNSUPPORTED_OTP_CHANNEL` | `422`/`503` | Push/SMS/email channel disabled (e.g., `PUSH_ADAPTER_ENABLED=false`) | Use enabled channel listed by `GET /config`. |
| `DELIVERY_ERROR` / `RECIPIENT_CONTACT_UNAVAILABLE` | `502`/`422` | Provider send failure or user lacks verified contact | Check user contact info; retry transient `502` asynchronously. |
| `SMS_INVALID_RESPONSE` / `SMS_PROVIDER_REJECTED` / `SMS_PROVIDER_TIMEOUT` / `SMS_PROVIDER_UNAVAILABLE` | `502`/`503` | SMS.ir gateway failure | Retry via outbox/backoff; never leak API key. |
| `EMAIL_PERMANENT_BOUNCE` / `EMAIL_SUPPRESSED` / `EMAIL_PROVIDER_UNAVAILABLE` | `422`/`503` | Hard bounce / suppression list / SMTP down | Do not retry permanent bounces or suppressed addresses. |
| `FRAME_TOO_LARGE` / `INVALID_FRAME` / `SUBSCRIPTION_LIMIT` | WS frame | WS frame exceeded limit, malformed JSON, or max subscriptions hit | Trim payload, fix frame schema, or unsubscribe unused topics. |
| WS close `4401` / `4403` / `4408` | WS close | Auth/ticket invalid (`4401`), origin/ACL forbidden (`4403`), slow client/timeout (`4408`) | `4401`: refresh + new ticket; `4403`: stop retry; `4408`: reconnect + REST snapshot. |
| `BRIDGE_DISABLED` / `BRIDGE_TOOL_FAILED` / `TOOL_DENIED` | `404`/`502`/`403` | Bridge off, upstream tool failed, or tool not allowlisted | Check `/config` modules and active grant scopes. |
| `GRANT_EXPIRED` / `GRANT_INVALID` / `GRANT_NOT_ACTIVE` / `GRANT_PARTY_MISMATCH` / `GRANT_STATE_CONFLICT` / `GRANT_TTL_EXCEEDED` | `403`/`409`/`422` | Cross-app grant invalid, pending, expired, or wrong app pair | Request/accept a new connection within allowed TTL. |
| `INSUFFICIENT_SCOPE` / `SCOPE_NOT_ALLOWED` / `POLICY_DENIED` / `OWNERSHIP_DENIED` / `TARGET_APPROVAL_REQUIRED` | `403` | Grant/policy denied action or dual-admin accept missing | Obtain required approval and minimal scope list. |
| `INVALID_BRIDGE_TARGET` / `UNTRUSTED_SOURCE` / `UNTRUSTED_TARGET` / `INVALID_EXPIRES_AT` / `INVALID_SCOPE` / `DUPLICATE_JSON_KEY` / `INVALID_JSON_CONSTANT` | `422`/`400`/`403` | Untrusted issuer/target, invalid JSON/NaN/duplicate key, bad TTL | Validate against `BRIDGE_TRUSTED_ISSUERS` allowlist and strict JSON. |
| `AI_UNAVAILABLE` / `TIMEOUT_UNCERTAIN` | `503`/`504` | AI provider outage isolated from core API | Degrade gracefully; never retry `TIMEOUT_UNCERTAIN` blindly without status check. |
| `AI_BUDGET_EXCEEDED` / `AI_LIMIT_EXCEEDED` / `AI_INPUT_TOO_LARGE` | `429`/`413`/`422` | Per-user/app budget or input limit exceeded | Reduce prompt/resource size or await quota reset. |
| `AI_EXTERNAL_DATA_FORBIDDEN` / `AI_ACTION_FORBIDDEN` | `403` | Policy blocked external AI egress or disallowed HITL action | Restrict resources to authorized internal sources. |
| `DIGEST_MISMATCH` / `PROPOSAL_EXPIRED` / `INVALID_PROPOSAL_ACTION` / `INVALID_PROPOSAL_PAYLOAD` / `INVALID_PROPOSAL_TARGET` | `409`/`410`/`422` | HITL canonical RFC 8785 digest mismatch, expired, or invalid proposal | Re-inspect proposal details; generate a fresh proposal if expired. |
| `EXTRACTION_FAILED` / `EXTRACTION_TIMEOUT` / `FILE_TOO_LARGE` / `UNSUPPORTED_FILE_TYPE` / `STORAGE_READ_ERROR` | `422`/`413`/`503` | RAG ingestion extraction failure or unsupported MIME | Convert to supported UTF-8 text/PDF within size cap. |
| `MCP_INVALID_AUDIENCE` | `401` | Bearer token `aud` != `mcp` | Acquire OAuth 2.1 PKCE token for the MCP audience. |
| MCP JSON-RPC `-32001` / `-32002` / `-32003` / `-32602` | `200` (RPC error) | Forbidden, rate-limited, timeout, or invalid params/banned tool | Inspect `error.code` & `error.message`; request exact `read:{operationId}` scope. |
