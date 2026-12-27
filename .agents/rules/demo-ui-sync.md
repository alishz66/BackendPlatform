# Rule: Demo UI & API Docs Synchronization

> **Scope:** Mandatory for ALL future modules, endpoints, contract changes, and releases (including Release 2 `V5.0` and Release 3 `V5.1`).

## Rule 1 — Same-PR Demo Sync
Whenever you add or modify a module, FastAPI router, WebSocket route, MCP tool, or request/response schema:
- Register/wire the module in `platform/src/core/dev_runtime.py` so `create_local_dev_app()` boots it cleanly with local mocks/SQLite.
- Add or update the corresponding interactive controls in `platform/demo_ui/` (`index.html`, `modules_core.js`, `modules_platform.js`, or a new `<250`-line module script).
- Do NOT consider a feature task complete until it can be exercised from `/demo` or the OpenAPI Explorer.

## Rule 2 — Real Requests Only
- Every action in `platform/demo_ui/` MUST execute real HTTP/WebSocket/JSON-RPC calls against the live local server via `DemoApp.helpers.apiCall(...)`.
- Never return hardcoded/fake JSON results in frontend JS to simulate backend behavior.
- Keep the dynamic `/openapi.json` Explorer tab working so every endpoint across the entire spec remains inspectable and runnable.

## Rule 3 — Strict Production Isolation
- Demo UI static routes, `/demo/api/mint-dev-tokens`, and local dev file download helpers MUST live ONLY in `platform/src/core/dev_ui.py` / `platform/src/core/dev_runtime.py` with `include_in_schema=False`.
- Never import or mount `dev_ui` or `dev_runtime` from production `platform/src/core/main.py`.
- `create_local_dev_app()` MUST continue raising `StartupError` when `ENVIRONMENT` or `APP_ENV` is `staging` or `production`.

## Rule 4 — Docs & CSP Non-Regression
- `/docs` (Swagger UI), `/redoc` (ReDoc), and `/demo` MUST render visually with zero blank-page CSP errors.
- `/api/v1/*`, `/mcp`, and `/openapi.json` MUST retain the strict baseline `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'; base-uri 'none'`.
- When `DOCS_ENABLED=false`, `/docs`, `/redoc`, and `/openapi.json` MUST return `404`.

## Rule 5 — Offline-First & RTL Design Craft
- `platform/demo_ui/` MUST have zero external CDN dependencies (no Google Fonts, no external JS/CSS frameworks) and zero inline `<script>` tags (`script-src 'self'`).
- Use RTL Persian (`dir="rtl" lang="fa"`) for UI copy while preserving exact English technical terms, HTTP methods, and paths in LTR monospace.
- Keep every file under ~250 lines and preserve both dark and light theme variables in `styles.css`.

## Rule 6 — Mandatory Verification Gate
Before finishing any task touching modules, routers, docs, or `platform/demo_ui/`:
1. `.venv\Scripts\ruff.exe check platform tests`
2. `.venv\Scripts\mypy.exe platform`
3. `.venv\Scripts\pytest.exe tests\unit\test_dev_runtime.py -q`
4. `.venv\Scripts\python.exe platform\docs\contract_diff.py`
5. When UI/docs routes or CSP change, visually verify `/docs`, `/redoc`, and `/demo` in a real browser with zero console errors.
