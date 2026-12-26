# Frontend & Operator Integration Guide

Covers every client runtime and cross-cutting protocol invariant across V4.0 Strict and V4.1 Additive APIs.

---

## 1. Angular / Web PWA (Signals + Web Locks + CSRF)

- **Token storage:** Keep the short-lived `access_token` in memory only (Angular `signal<string | null>(null)`). Never store access/refresh tokens in `localStorage` or `sessionStorage`.
- **Refresh cookie:** Browser automatically sends `HttpOnly; Secure; SameSite=Lax; Path=/` cookie `__Host-rt` (`credentials: 'include'`).
- **Single-flight refresh with Web Locks:** Because concurrent refresh replays trigger **`401 REFRESH_REUSED`** and revoke the entire token family, wrap refresh in `navigator.locks.request('auth-refresh', ...)`:
  1. On first `401 TOKEN_EXPIRED`, acquire Web Lock.
  2. Call `GET /api/v1/auth/csrf` (cookie-only) → store `X-CSRF-Token` in memory.
  3. Call `POST /api/v1/auth/refresh` with `X-CSRF-Token` + `credentials: 'include'`.
  4. Update access token signal and broadcast via `BroadcastChannel('auth')` to sibling tabs; replay queued requests once.
  5. Do **not** log out on `503 SERVICE_UNAVAILABLE` (Redis Control outage).
- **Idempotency:** Generate a fresh `crypto.randomUUID()` for `Idempotency-Key` on every mutating request listed in `ROUTES_INDEX.md` (reuse the same key only on network retry of the identical body; never mutate payload under the same key or server returns `409 IDEMPOTENCY_CONFLICT`).

## 2. Flutter / Native Mobile (`/auth/native/*` + Keystore + Mutex + App Links)

- **Endpoints:** Use `POST /api/v1/auth/native/login`, `POST /api/v1/auth/native/otp/verify`, `POST /api/v1/auth/native/refresh`, and `POST /api/v1/auth/native/logout` (`204`). Native routes omit cookies and CSRF headers.
- **Secure storage:** Persist `refresh_token` exclusively in Android Keystore / iOS Keychain (e.g., `flutter_secure_storage` with `encryptedSharedPreferences: true`). Keep `access_token` in memory.
- **Refresh mutex:** Serialize token refresh through a single `Completer<String?>` / mutex in the HTTP interceptor (Dio/http). Concurrent calls wait for the in-flight refresh result so a rotated token is never reused (`REFRESH_REUSED`).
- **Deep/App Links for Payments:** Handle `303 See Other` redirect target (`https://{app_domain}/payment/result?...`) via Android App Links / iOS Universal Links. Treat query parameters as UI hints only — always verify finality via `GET /api/v1/intents/{id}/status`.
- **WebSocket header:** Set `X-Client-Mode: native` when requesting `POST /api/v1/realtime/tickets` if native WebSocket clients omit an `Origin` header.

## 3. Admin Panel (`admin.{domain}` + MFA + Strong `ETag`)

- **Host & audience isolation:** Serve the admin SPA from a separate origin (`admin.{domain}`). Admin tokens use audience `{app_id}-admin` and cookie `__Host-admin-rt` (CSRF via `GET /api/v1/admin/auth/csrf`, refresh via `POST /api/v1/admin/auth/refresh`, logout via `POST /api/v1/admin/auth/logout`).
- **MFA login flow:** `POST /api/v1/admin/auth/login` returns `mfa_ticket` (`expires_in`). Complete login via `POST /api/v1/admin/auth/mfa` with a fresh 6-digit TOTP `code`. Enrollment/recovery is out-of-band CLI (`D-08`).
- **6 MFA-gated mutating operations** (require body `code` + anti-replay RFC 6238 time-step):
  - `post_admin_users_id_roles`
  - `post_admin_settings_key`
  - `post_admin_payments_id_refunds`
  - `post_admin_refunds_id_decision`
  - `post_admin_connections_id_accept`
  - `post_admin_ai_proposals_id_decision`
- **Strong `ETag` concurrency (`D-13`):**
  - `GET /api/v1/admin/settings` and `GET /api/v1/admin/roles` return strong `ETag: "{version}"`.
  - `POST /api/v1/admin/settings/{key}` **requires** `If-Match` (`428` missing, `412` stale) + `Idempotency-Key` + `code`.
  - `PUT /api/v1/admin/flags/{key}` uses `body.version` + `Idempotency-Key` (V4.0 compat).
  - `PUT /api/v1/admin/roles/{id}` enforces `version` check internally (no `If-Match`/`Idempotency-Key`/MFA header in V4.0; queued for next breaking revision).
  - V4.1+ mutating storage routes (`PATCH /files/{id}`, `PATCH /files/folders/{id}`, `PUT /admin/storage/quotas/{scope_id}`, `restore`, `purge`) standardize on `If-Match`.

## 4. Realtime WebSockets (Tickets, `seq`, Close Codes)

- **Never put JWTs or tickets in query strings** — server rejects query-string tokens immediately with `4401`.
- **Handshake:**
  1. Call `POST /api/v1/realtime/tickets` (or `/admin/realtime/tickets`), receiving `201 StreamTicket` (`expires_in` 1..30s, single-use, bound to `(principal_id, session_id, audience)`).
  2. Open `wss://{host}/api/v1/realtime/ws` (or `/admin/realtime/ws`). Browser clients must match `WS_ALLOWED_ORIGINS`.
  3. Send first frame within auth timeout: `{"type":"auth","ticket":"<ticket>"}`.
  4. Wait for `{"type":"ready","heartbeat_sec":...,"session_expires_at":"..."}`.
- **Subscriptions & monotonic `seq`:** Send `{"type":"subscribe","topic":"...","resource_id":"...","last_seq":42}`. Persist last seen `seq` per topic. On gap/buffer overflow, server emits `sync_required` — fetch the latest REST snapshot and resubscribe with updated `last_seq`.
- **Close codes:**
  - `4401`: invalid/expired/reused ticket, query token forbidden, auth timeout, or `control.session_revoked`. Action: refresh access token, mint new ticket, reconnect (unless signed out).
  - `4403`: disallowed `Origin` or forbidden channel. Action: stop reconnecting; fix origin/permissions.
  - `4408`: slow client or heartbeat timeout. Action: reconnect with jittered backoff and run REST resync.

## 5. MCP Server (Streamable HTTP + OAuth 2.1 PKCE)

- **Endpoint:** `POST /mcp` (disabled by default; returns `404` when `mcp_enabled=false`).
- **Auth:** OAuth 2.1 Bearer token (`aud=mcp`) obtained via **Authorization Code + PKCE (`S256` only; `plain` rejected)** on loopback/allowlisted redirect URI, plus `Origin` header matching `mcp_allowed_origins`.
- **Least-privilege scopes:** Request only the exact `read:{operationId}` scopes needed (see `PERMISSION_MATRIX.md` §5). Admin-tier tools additionally require `is_admin=true`.
- **Read-only guarantees:** Zero SQL, shell, credential, raw-file, or mutating tools exist. `post_knowledge_search` injects a fresh per-request UUID4 `Idempotency-Key` server-side (`SC-02`) and clamps `limit <= 5`; `get_admin_jobs` clamps `limit <= 100` (`D-04`).
- **Duplicate JSON keys:** Server rejects duplicate keys in JSON-RPC payloads with `400`.

## 6. AI Gateway & Human-in-the-Loop (HITL)

- **Async runs:** `POST /api/v1/ai/runs` (and `/admin/ai/runs`) returns `202 Run` (`queued`). Track status via `GET /api/v1/ai/runs/{id}` or WS events, and cancel via `POST /api/v1/ai/runs/{id}/cancel`.
- **Task enum (`D-06`):** Supply one of `summarize`, `explain_metrics`, `search_knowledge`, `draft_report`.
- **Graceful outage isolation:** If an upstream LLM is down, endpoints return `503 AI_UNAVAILABLE` without affecting core/auth/billing availability.
- **HITL proposals:** `GET /api/v1/admin/ai/proposals/{id}` exposes RFC 8785 canonical `digest` and `expires_at`. A **different** admin (`requester != approver`) approves/rejects via `POST /api/v1/admin/ai/proposals/{id}/decision` with MFA `code` and `Idempotency-Key`.

## 7. Single-Owner CORS (`ADR-03`)

- CORS is owned by **one** layer only — the outer ASGI `CORSMiddleware` (do **not** add duplicate `Access-Control-Allow-Origin` headers in Nginx).
- Separate exact-match allowlists: `WEB_ORIGINS`, `ADMIN_ORIGINS`, `WS_ALLOWED_ORIGINS`, `STORAGE_CORS`. Wildcards (`*`) and dynamic origin reflection are forbidden.
- Because `CORSMiddleware` wraps error handlers, `4xx`/`5xx` and `OPTIONS` preflights include consistent CORS headers plus `X-Request-Id`.

## 8. Payments (3 Gateways + `303` Callback)

- **Providers:** Query `GET /api/v1/payments/providers` (`zarinpal`, `zibal`, `nextpay` — only enabled ones returned).
- **Integer IRR (`ADR-04`, `D-14`):** All amounts are `int64` IRR (`1 <= amount <= 9007199254740991`). NextPay divides by 10 internally and rejects `amount % 10 != 0` with `422` (never rounds).
- **Redirect flow:**
  1. Product backend creates an intent via service-to-service `POST /api/v1/internal/intents`.
  2. Client calls `POST /api/v1/intents/{id}/payments` with `Idempotency-Key` and redirects browser to `redirect_url`.
  3. Gateway returns to `GET /api/v1/payments/callback/{provider}`; backend verifies server-side against DB amount, strips sensitive gateway query params (`Authority`, `trackId`, `trans_id`, `amount`), and emits **`303 See Other`** to the clean frontend result URL.
  4. Frontend confirms status with `GET /api/v1/intents/{id}/status`.
- **Refund guardrails (`HITL A4`, `SC-11`):** Never blindly retry `unknown` refunds (`REFUND_UNKNOWN_NO_RETRY`). NextPay refunds older than 20 minutes move to `manual_required` for Finance ops handling.

## 9. File Upload & Download (V4 Presigned + V4.1 `local-upload` / `confirm-async` / `CSP: sandbox`)

- **Strict V4 flow (sync AV <= 25 MiB):**
  1. `POST /api/v1/files/upload-url` with `size >= 1` + `Idempotency-Key` → returns `Upload {id, url, expires_at}`.
  2. `PUT`/`POST` file bytes directly to `url` (S3 presigned URL, or `POST /api/v1/files/local-upload/{token}` in local/single-node mode — HMAC-signed, zero Bearer required). FastAPI never buffers large files (`MAX_BODY_BYTES=1MB`).
  3. `POST /api/v1/files/{id}/confirm` with `Idempotency-Key` → synchronous magic-byte + ClamAV check → returns `200 File` only when `scan_state == "clean"`.
  4. `DELETE /api/v1/files/{id}` is strictly **soft-delete** (`D-14`; no `?permanent=true`).
- **V4.1 async AV (> 25 MiB):** Use `POST /api/v1/files/{id}/confirm-async` → returns `202 FileMetadata`; poll `GET /api/v1/files/{id}/metadata` (supports `If-None-Match` → `304`) or await WS `file.scanned`.
- **Multipart (`>= 5 MiB` parts):** `POST /files/multipart/initiate` (`201`) → upload parts → `POST /files/{id}/multipart/complete` (or `DELETE /files/{id}/multipart` to abort).
- **Safe streaming & downloads:** `GET /api/v1/files/{id}/content` supports `HTTP Range` (`206` / `416`), `X-Content-Type-Options: nosniff`, RFC 5987 `Content-Disposition`, and mandatory **`Content-Security-Policy: sandbox`** on same-origin `inline` previews. Unscanned/quarantined files are blocked (`423`).
- **Trash & permanent purge:** `POST /api/v1/files/{id}/restore` recovers trashed items; `POST /api/v1/files/{id}/purge` permanently removes trashed files.
