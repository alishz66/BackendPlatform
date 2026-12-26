# Codex | Backend Core Platform only

Implement only the reusable Python backend core in the target repository. Treat this package as design documents. Do not implement example apps, domain workflows, client UIs or admin UIs. Exclude appendix/ from all planning, indexing, generation and acceptance criteria. No demo app, business tables, sample login or permanent fixture.

Read README_FA.md and Implementation.md. Locate relevant operation IDs in contracts/Routes.md before reading only the needed parts of contracts/OpenAPI.json. Apply Foundation.md, Operations.md, AI_Bridge.md, Clients.md and Admin.md by feature. Keep contracts/MCP.json read-only in behavior. Document discrepancies and preserve reference files.

Use Docker Compose on Windows-compatible paths. Implement in order:
1. Registry, configuration, core-only boot, Docker, isolated PostgreSQL migrations, Redis and health.
2. Identity, RBAC, MFA, audit, secure admin APIs, CORS and sessions.
3. Outbox, workers, scheduler, storage, notifications, WebSocket.
4. Generic payment intents, three provider adapters and reconciliation.
5. Bridge, scoped service identities, optional MCP and AI, budget, approvals, retrieval.
6. Empty template generator, contract export, monitoring, recovery, load tests and hardening.

Use independent temporary fixtures only. Mock external providers in tests. No real messages, purchases, trades, deployment or destructive restore. Verify installed protocol versions against official references. Continue through unblocked tasks. Record implementation file, test evidence and status per operation in IMPLEMENTATION_MATRIX.md. Maintain PROGRESS.md and RESUME.md. Only count tested work as verified. Report outstanding gaps in Persian.
