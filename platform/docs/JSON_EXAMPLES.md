# JSON Request & Response Examples

Concise copy-paste payloads aligned with `openapi_v4_strict.json` and `openapi_v41_additive.json`. All identifiers and tokens are synthetic placeholders.

## 1. Auth (Web Cookie & Native Mobile)

### `POST /api/v1/auth/otp/request` (`202`)
```json
{ "mobile": "+989120000000", "purpose": "login" }
```

### `POST /api/v1/auth/native/login` (`200`)
```json
{ "identifier": "user@example.com", "password": "<PASSWORD>", "device": "flutter-ios-18" }
```
Response:
```json
{
  "access_token": "<JWT_ACCESS_TOKEN>",
  "token_type": "Bearer",
  "expires_in": 900,
  "refresh_token": "<OPAQUE_NATIVE_REFRESH>"
}
```

### `GET /api/v1/auth/csrf` (`200`)
```json
{ "csrf_token": "<SESSION_BOUND_HMAC_TOKEN>" }
```

## 2. Admin MFA & Optimistic Concurrency (`ETag`)

### `POST /api/v1/admin/auth/login` (`200`) → `POST /api/v1/admin/auth/mfa` (`200`)
```json
{ "mfa_ticket": "<TICKET>", "code": "123456" }
```

### `POST /api/v1/admin/settings/support_email` (`200`)
Headers: `Authorization: Bearer <ADMIN_JWT>`, `Idempotency-Key: <UUID>`, `If-Match: "3"`
```json
{ "value": "support@example.com", "code": "123456" }
```
Response:
```json
{ "key": "support_email", "value": "support@example.com", "version": 4 }
```

### `PUT /api/v1/admin/flags/new_checkout` (`200`)
Headers: `Authorization: Bearer <ADMIN_JWT>`, `Idempotency-Key: <UUID>`
```json
{ "enabled": true, "version": 1 }
```

## 3. Realtime WebSocket Frames (`/api/v1/realtime/ws`)

Ticket request (`POST /api/v1/realtime/tickets` → `201`):
```json
{ "ticket": "<SINGLE_USE_TICKET>", "expires_in": 30 }
```
Client auth frame (first frame):
```json
{ "type": "auth", "ticket": "<SINGLE_USE_TICKET>" }
```
Server ready frame:
```json
{ "type": "ready", "heartbeat_sec": 30, "session_expires_at": "2026-12-26T21:30:00Z" }
```
Client subscribe frame:
```json
{ "type": "subscribe", "topic": "files", "resource_id": "file-123", "last_seq": 7 }
```
Server gap recovery frame:
```json
{ "type": "sync_required", "topic": "files", "resource_id": "file-123", "expected_seq": 12 }
```

## 4. Storage V4.0 Strict & V4.1 Additive

### `POST /api/v1/files/upload-url` (`200`, `Idempotency-Key` required)
```json
{ "filename": "report.pdf", "content_type": "application/pdf", "size": 10240 }
```
Response (`Upload` — zero extra fields):
```json
{ "id": "file-01j9abc", "url": "https://storage.example.com/presigned/...", "expires_at": "2026-12-26T21:15:00Z" }
```

### `POST /api/v1/files/{id}/confirm` (`200 File`) / `confirm-async` (`202 FileMetadata`)
V4 `File` response (zero extra fields):
```json
{ "id": "file-01j9abc", "url": "https://api.example.com/api/v1/files/file-01j9abc/content", "expires_at": "2026-12-26T21:30:00Z" }
```

### `POST /api/v1/files/multipart/initiate` (`201`, V4.1b)
```json
{
  "filename": "archive.zip",
  "content_type": "application/zip",
  "size_bytes": 10485760,
  "part_size_bytes": 5242880,
  "folder_id": null
}
```

## 5. Payments & Refunds (Integer IRR)

### `POST /api/v1/internal/intents` (`200`, service JWT + `Idempotency-Key`)
```json
{ "subject": "user-01j9abc", "reference": "order-2026-0001", "amount": 500000 }
```

### `POST /api/v1/intents/{id}/payments` (`200`, `Idempotency-Key`)
```json
{ "provider": "zarinpal" }
```
Response:
```json
{
  "id": "pay-01j9xyz",
  "intent_id": "int-01j9xyz",
  "provider": "zarinpal",
  "status": "pending",
  "amount": 500000,
  "refunded": 0,
  "redirect_url": "https://www.zarinpal.com/pg/StartPay/A000000000000",
  "reference": "order-2026-0001"
}
```

### `POST /api/v1/admin/payments/{id}/refunds` (`200`, MFA + `Idempotency-Key`)
```json
{ "amount": 100000, "reason": "Duplicate payment", "code": "123456" }
```

## 6. AI Gateway, HITL & Knowledge RAG

### `POST /api/v1/ai/runs` (`202`, `Idempotency-Key`)
```json
{ "task": "summarize", "message": "Summarize key risks in the attached PDF.", "resource_ids": ["file-01j9abc"] }
```

### `POST /api/v1/admin/ai/proposals/{id}/decision` (`200`, MFA + `Idempotency-Key`)
```json
{ "decision": "approve", "code": "123456" }
```

### `POST /api/v1/knowledge/search` (`200`, `Idempotency-Key`, `limit <= 5`)
```json
{ "query": "CORS policy allowlist", "limit": 5 }
```
Response (`Answer` — zero extra fields):
```json
{ "excerpts": ["CORS is owned by the outer ASGI middleware."], "document_ids": ["doc-01j9abc"] }
```

## 7. MCP Streamable HTTP (`POST /mcp`)

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": {
    "name": "post_knowledge_search",
    "arguments": { "query": "CORS policy", "limit": 5 }
  }
}
```
Response:
```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "result": {
    "isError": false,
    "content": [
      { "type": "text", "text": "{\"excerpts\":[\"CORS is owned by the outer ASGI middleware.\"],\"document_ids\":[\"doc-01j9abc\"]}" }
    ]
  }
}
```
