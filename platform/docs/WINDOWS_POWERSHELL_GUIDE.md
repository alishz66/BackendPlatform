# Windows PowerShell 5.1 Setup & Operations Guide

> **Critical Host Note:** On Windows machines where `python` resolves to legacy Python 2.7 (`C:\Python27\python.exe`), **always invoke `py -3` or `.venv\Scripts\python.exe`**. PowerShell 5.1 does not support `&&` or `||` — chain commands with `;` and check `$LASTEXITCODE`.

## 1. Create & Populate `.venv`

```powershell
Set-Location D:\Projects\personal\BackendPlatform

# Verify Python 3.12+
py -3 --version

# Create virtual environment
py -3 -m venv .venv

# Upgrade pip and install locked/dev dependencies
.venv\Scripts\python.exe -m pip install --upgrade pip
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

Optional production extras (install only when needed):
```powershell
.venv\Scripts\python.exe -m pip install -e ".[pg,s3,ai,mcp,media,otel]"
```

## 2. Run Verification Gates (Lint, Typecheck, Build, Tests)

```powershell
# Ruff lint
.venv\Scripts\ruff.exe check platform tests
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Mypy typecheck
.venv\Scripts\mypy.exe platform
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Bytecode compile check
.venv\Scripts\python.exe -m compileall -q platform
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# Full pytest suite (dual-mode SQLite Async + protocol-faithful mocks)
.venv\Scripts\pytest.exe -q
```

Contract-only verification:
```powershell
# Zero-dependency OpenAPI + MCP contract diff
.venv\Scripts\python.exe platform\docs\contract_diff.py

# JSON output for CI
.venv\Scripts\python.exe platform\docs\contract_diff.py --json

# Contract parity pytest suite
.venv\Scripts\pytest.exe tests\contracts\test_openapi_contract_parity.py tests\contracts\test_mcp_server.py -q
```

## 3. Run the Platform CLI (`platform/cli.py`)

Invoke the platform CLI via `.venv\Scripts\python.exe platform\cli.py`:
```powershell
# Display all supported subcommands and options
.venv\Scripts\python.exe platform\cli.py --help
```

Common workflows (see `--help` for exact flags):
- Scaffold a new product app under `apps/<app_id>/`
- Generate typed client SDK (`generate-sdk`; `generate-client` is a thin alias per `SC-19`)
- Validate environment / secrets / `alembic heads` (must return exactly 1 head)
- Manage out-of-band admin MFA enrollment / recovery (`D-08`)

## 4. Docker Desktop & External Verification (`EXTERNAL_VERIFICATION_REQUIRED`)

When `docker` / `psql` / `pgBackRest` / `ClamAV` / `MinIO` are not installed on the local Windows workstation, unit, contract, and integration suites run against dual-mode local adapters (`aiosqlite` + in-memory Redis Streams/Control + mocked S3/AV/SMS/SMTP/payment/AI providers).

> **Important (`EXTERNAL_VERIFICATION_REQUIRED`):** SQLite tests cannot prove PostgreSQL-only guarantees. Before any production Go-Live, install **Docker Desktop (WSL2 backend)** and execute full staging verification against live services:
> - **PostgreSQL 16+ (`pgvector`):** `UNIQUE NULLS NOT DISTINCT`, `FORCE ROW LEVEL SECURITY`, `SELECT ... FOR UPDATE` MVCC races, and `pgvector` ANN recall
> - **Dual Redis instances:** `allkeys-lru` cache vs `noeviction` + AOF control instance, ACL prefixes, and Lua atomic counters
> - **ClamAV + MinIO/S3:** live malware EICAR quarantine, presigned SigV4 upload, multipart `ListParts` verification, and retention rules
> - **`pgBackRest` PITR:** RPO `<= 5m` / RTO `<= 60m` backup & isolated restore drill (`ADR-08`)
> - **External providers:** SMS.ir, SMTP, ZarinPal / Zibal / NextPay sandboxes, and real AI provider endpoints

When Docker Desktop is running, invoke Compose from `platform/` passing the repo-root env file (`SC-17`):
```powershell
Set-Location D:\Projects\personal\BackendPlatform\platform
docker compose --env-file ..\.env up -d
```

## 5. Importing the Postman Collection

1. Open Postman → **Import** → select `platform/docs/postman_collection.json`.
2. Configure environment variables (`base_url`, `access_token`, `admin_access_token`, `csrf_token`, `service_token`, `mcp_token`, `mcp_origin`).
3. Leave secret variables blank in source control — never commit populated tokens or passwords.
