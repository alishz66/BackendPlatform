# BackendPlatform Workspace Rules

Always-on repository rules for developers and AI agents working in `BackendPlatform`.

## Host & Runtime Conventions
- On Windows hosts where `python` resolves to legacy Python 2.7, **always use `py -3` or `.venv\Scripts\python.exe`**.
- Never create `platform/__init__.py` (it shadows Python's stdlib `platform` module).
- Never read, print, or commit `.env`, `*.pem`, `*.key`, `*.pfx`, `id_rsa*`, or real secrets.
- Keep every single file write/edit focused and under ~250 lines.

## Mandatory Demo UI & Docs Sync Contract
Every new module, router, endpoint, or changed API contract MUST keep the interactive local Demo UI (`/demo`) and API docs (`/docs`, `/redoc`) synchronized and working before a task is marked complete.

Follow the full checklist in `.agents/rules/demo-ui-sync.md`:
1. Update `platform/src/core/dev_runtime.py` when adding/changing modules or services.
2. Update `platform/demo_ui/` (dedicated tab/panel or controls) using real live API calls — never faked/stubbed JS responses.
3. Keep all dev UI/token/download helpers strictly isolated in `dev_runtime.py` / `dev_ui.py` (`include_in_schema=False`); never mount them in production `core.main:create_app`.
4. Preserve scoped CSP on `/docs`, `/redoc`, and `/demo`, keep `default-src 'none'` on `/api/v1/*`, and keep `DOCS_ENABLED=false` returning `404` on `/docs`, `/redoc`, and `/openapi.json`.
5. Keep `platform/demo_ui/` offline-first (zero external CDNs, zero inline `<script>` tags, RTL Persian UX with exact English technical terms).
6. Run `ruff`, `mypy`, `pytest tests/unit/test_dev_runtime.py`, and `platform/docs/contract_diff.py` before committing.
