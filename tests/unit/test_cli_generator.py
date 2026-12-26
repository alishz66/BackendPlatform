"""Unit tests for BackendPlatform CLI (16 commands) and empty app template (T-6.1)."""

from __future__ import annotations

import ast
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_PATH = REPO_ROOT / "platform" / "cli.py"
VENV_PYTHON = REPO_ROOT / ".venv" / "Scripts" / "python.exe"
OPENAPI_BASELINE = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"

FORBIDDEN_TEMPLATE_TOKENS = (
    "appendix",
    "sample_password",
    "changeme",
    "example.com",
    "todo_app",
    "ecommerce",
    "blog_post",
)


def _run_cli(
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    python_exe = str(VENV_PYTHON if VENV_PYTHON.is_file() else Path(sys.executable))
    return subprocess.run(
        [python_exe, str(CLI_PATH), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    assert proc.returncode == 0, f"CLI failed ({proc.returncode}): stderr={proc.stderr}"
    parsed = json.loads(proc.stdout)
    assert isinstance(parsed, dict)
    return parsed


def _load_generated_app(app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("BACKEND_PLATFORM_ROOT", str(REPO_ROOT / "platform"))
    monkeypatch.setenv("ENVIRONMENT", "development")
    main_py = app_dir / "main.py"
    spec = importlib.util.spec_from_file_location(f"gen_app_{app_dir.name}", main_py)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.app


@pytest.mark.asyncio
async def test_create_app_empty_scaffold_and_boots_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_dir = tmp_path / "my-clean-app"
    proc = _run_cli("create-app", "my-clean-app", "--out", str(app_dir))
    payload = _parse_json_stdout(proc)

    assert payload["ok"] is True
    assert payload["app_id"] == "my-clean-app"
    assert payload["enabled_modules"] == ["core"]
    assert set(payload["files_created"]) == {
        ".env.example",
        "README.md",
        "alembic.ini",
        "app.json",
        "main.py",
    }

    # Verify zero appendix / example-app / sample-password tokens across scaffold files.
    for created_file in app_dir.iterdir():
        text_lower = created_file.read_text(encoding="utf-8").lower()
        for forbidden in FORBIDDEN_TEMPLATE_TOKENS:
            assert forbidden not in text_lower, f"{forbidden!r} leaked into {created_file.name}"

    app = _load_generated_app(app_dir, monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for path in ("/api/v1/health/live", "/api/v1/health/ready"):
            resp = await client.get(path)
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}
        cfg_resp = await client.get("/api/v1/config")
        assert cfg_resp.status_code == 200
        cfg = cfg_resp.json()
        assert cfg["app_id"] == "my-clean-app"
        assert cfg["modules"] == ["core"]


def test_create_app_validation_guards(tmp_path: Path) -> None:
    # Unsafe app_id values
    for bad_id in ("../evil", "BAD_UPPER", "a", "con", "foo/bar", "a b"):
        proc = _run_cli("create-app", bad_id, "--out", str(tmp_path / "x"))
        assert proc.returncode == 2, f"Expected exit 2 for {bad_id!r}, got {proc.returncode}"

    # Non-empty target directory refused
    non_empty = tmp_path / "non-empty"
    non_empty.mkdir()
    (non_empty / "existing.txt").write_text("keep", encoding="utf-8")
    proc = _run_cli("create-app", "valid-app", "--out", str(non_empty))
    assert proc.returncode == 2

    # Missing module dependency refused
    proc = _run_cli(
        "create-app",
        "dep-fail",
        "--out",
        str(tmp_path / "dep-fail"),
        "--modules",
        "core,storage",
    )
    assert proc.returncode == 2

    # Unknown module refused
    proc = _run_cli(
        "create-app",
        "unk-fail",
        "--out",
        str(tmp_path / "unk-fail"),
        "--modules",
        "core,nonexistent",
    )
    assert proc.returncode == 2


def test_list_apps_and_modules_and_stdlib_platform_not_shadowed(tmp_path: Path) -> None:
    app_a = tmp_path / "app-alpha"
    app_b = tmp_path / "app-beta"
    _parse_json_stdout(_run_cli("create-app", "app-alpha", "--out", str(app_a)))
    _parse_json_stdout(
        _run_cli("create-app", "app-beta", "--out", str(app_b), "--modules", "core,identity")
    )
    (tmp_path / "unrelated").mkdir()

    listed = _parse_json_stdout(_run_cli("list-apps", "--root", str(tmp_path)))
    assert listed["count"] == 2
    assert [row["app_id"] for row in listed["apps"]] == ["app-alpha", "app-beta"]

    mods = _parse_json_stdout(_run_cli("list-modules", "--format", "json"))
    mod_map = {m["module_id"]: m for m in mods["modules"]}
    assert mods["count"] == 12
    assert mod_map["core"]["default_enabled"] is True
    assert mod_map["identity"]["dependencies"] == ["core"]
    assert mod_map["knowledge"]["dependencies"] == ["core", "identity", "storage"]
    assert mod_map["ai"]["default_enabled"] is False
    assert mod_map["mcp"]["default_enabled"] is False

    # Table mode also succeeds cleanly
    table_proc = _run_cli("list-modules", "--format", "table")
    assert table_proc.returncode == 0
    assert "MODULE" in table_proc.stdout
    assert "knowledge" in table_proc.stdout


def test_enable_and_disable_module_dependency_guards(tmp_path: Path) -> None:
    app_dir = tmp_path / "mod-app"
    _parse_json_stdout(_run_cli("create-app", "mod-app", "--out", str(app_dir)))

    # Missing dependency blocked (storage requires identity)
    blocked = _run_cli("enable-module", str(app_dir), "storage")
    assert blocked.returncode == 1
    assert "identity" in blocked.stderr

    # Enable identity then storage
    res_id = _parse_json_stdout(_run_cli("enable-module", str(app_dir), "identity"))
    assert "identity" in res_id["enabled_modules"]
    res_st = _parse_json_stdout(_run_cli("enable-module", str(app_dir), "storage"))
    assert "storage" in res_st["enabled_modules"]

    # Refuse disabling core
    core_block = _run_cli("disable-module", str(app_dir), "core")
    assert core_block.returncode == 1

    # Refuse disabling identity while storage is enabled
    in_use = _run_cli("disable-module", str(app_dir), "identity")
    assert in_use.returncode == 1
    assert "storage" in in_use.stderr

    # Disabling storage succeeds non-destructively
    dis_st = _parse_json_stdout(_run_cli("disable-module", str(app_dir), "storage"))
    assert dis_st["data_deleted"] is False
    assert "storage" not in dis_st["enabled_modules"]
    assert "storage" in dis_st["disabled_modules"]


def test_validate_config_and_zero_secret_leakage(tmp_path: Path) -> None:
    sentinel_secret = "super-unique-sentinel-value-9876543210"
    local_env = tmp_path / "local.env"
    local_env.write_text(
        "\n".join(
            [
                "APP_ID=local-check",
                "ENVIRONMENT=development",
                "DEBUG=true",
                "APP_URL=http://localhost:8000",
                f"SESSION_SECRET={sentinel_secret}",
            ]
        ),
        encoding="utf-8",
    )
    ok_res = _parse_json_stdout(
        _run_cli("validate-config", "--env-file", str(local_env), "--env", "local")
    )
    assert ok_res["ok"] is True
    assert "SESSION_SECRET" in ok_res["secrets_present"]
    assert sentinel_secret not in ok_res["config"].values()
    assert sentinel_secret not in json.dumps(ok_res)

    # Production rejects DEBUG=true and localhost without echoing secret value
    prod_debug = _run_cli("validate-config", "--env-file", str(local_env), "--env", "production")
    assert prod_debug.returncode == 1
    assert sentinel_secret not in prod_debug.stdout
    assert sentinel_secret not in prod_debug.stderr

    prod_localhost_env = tmp_path / "prod-local.env"
    prod_localhost_env.write_text(
        "\n".join(
            [
                "APP_ID=prod-check",
                "ENVIRONMENT=production",
                "DEBUG=false",
                "DOCS_ENABLED=false",
                "MOCK_MODE=false",
                "SANDBOX_MODE=false",
                "APP_URL=http://localhost:8000",
                f"SESSION_SECRET={sentinel_secret}",
            ]
        ),
        encoding="utf-8",
    )
    prod_local = _run_cli("validate-config", "--env-file", str(prod_localhost_env))
    assert prod_local.returncode == 1
    assert "localhost" in prod_local.stderr.lower()
    assert sentinel_secret not in prod_local.stdout
    assert sentinel_secret not in prod_local.stderr


def test_generate_secrets_writes_files_without_leaking_stdout(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    proc = _run_cli("generate-secrets", "--out", str(secrets_dir))
    payload = _parse_json_stdout(proc)

    assert payload["ok"] is True
    assert payload["secrets_printed"] is False
    assert "BEGIN PRIVATE KEY" not in proc.stdout
    assert "BEGIN PUBLIC KEY" not in proc.stdout

    priv_pem = (secrets_dir / "jwt_private_key.pem").read_bytes()
    pub_pem = (secrets_dir / "jwt_public_key.pem").read_bytes()
    serialization.load_pem_private_key(priv_pem, password=None)
    serialization.load_pem_public_key(pub_pem)

    for secret_name in (
        "session_secret",
        "csrf_secret",
        "otp_secret",
        "storage_signing_secret",
        "encryption_master_key",
    ):
        raw_val = (secrets_dir / secret_name).read_text(encoding="utf-8").strip()
        assert len(raw_val) >= 32
        assert raw_val not in proc.stdout
        assert raw_val not in proc.stderr

    env_tmpl = (secrets_dir / "secrets.env.template").read_text(encoding="utf-8")
    assert "SESSION_SECRET_FILE=" in env_tmpl
    assert (secrets_dir / "session_secret").read_text(encoding="utf-8").strip() not in env_tmpl

    # Refuse overwrite without --force
    refuse = _run_cli("generate-secrets", "--out", str(secrets_dir))
    assert refuse.returncode == 1


def test_doctor_passes_on_clean_repo_and_flags_nginx_cors_duplication(tmp_path: Path) -> None:
    clean = _run_cli("doctor", "--json")
    clean_payload = _parse_json_stdout(clean)
    assert clean_payload["ok"] is True
    assert clean_payload["failed"] == 0
    check_map = {c["check"]: c["status"] for c in clean_payload["checks"]}
    assert check_map["python_version"] == "pass"
    assert check_map["venv_packages"] == "pass"
    assert check_map["nginx_cors"] == "pass"
    assert check_map["compose_presence"] == "pass"

    # Inject duplicate Access-Control-Allow-Origin header into temp nginx dir
    bad_nginx = tmp_path / "nginx"
    bad_nginx.mkdir()
    (bad_nginx / "client.conf.template").write_text(
        'server {\n  add_header Access-Control-Allow-Origin "*";\n}\n',
        encoding="utf-8",
    )
    bad = _run_cli("doctor", "--nginx-dir", str(bad_nginx), "--json")
    assert bad.returncode == 1
    bad_payload = json.loads(bad.stdout)
    bad_checks = {c["check"]: c for c in bad_payload["checks"]}
    assert bad_checks["nginx_cors"]["status"] == "fail"
    assert "client.conf.template:2" in bad_checks["nginx_cors"]["detail"]


def test_generate_openapi_sdk_and_generate_client_alias(tmp_path: Path) -> None:
    v4_out = tmp_path / "openapi-v4.json"
    v4_info = _parse_json_stdout(
        _run_cli("generate-openapi", "--out", str(v4_out), "--profile", "v4")
    )
    assert str(v4_info["openapi_version"]).startswith("3.1")
    assert v4_info["operations"] == 85

    baseline = json.loads(OPENAPI_BASELINE.read_text(encoding="utf-8"))
    baseline_ops = {
        op["operationId"]
        for item in baseline["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and isinstance(op.get("operationId"), str)
    }
    live_v4 = json.loads(v4_out.read_text(encoding="utf-8"))
    live_v4_ops = {
        op["operationId"]
        for item in live_v4["paths"].values()
        for op in item.values()
        if isinstance(op, dict) and isinstance(op.get("operationId"), str)
    }
    assert live_v4_ops == baseline_ops

    full_out = tmp_path / "openapi-full.json"
    full_info = _parse_json_stdout(
        _run_cli("generate-openapi", "--out", str(full_out), "--profile", "full")
    )
    assert str(full_info["openapi_version"]).startswith("3.1")
    assert full_info["operations"] > 85

    for target, expected_file in (
        ("angular", "api-client.service.ts"),
        ("flutter", "api_client.dart"),
        ("python", "client.py"),
    ):
        sdk_dir = tmp_path / f"sdk-{target}"
        res = _parse_json_stdout(
            _run_cli(
                "generate-sdk",
                "--target",
                target,
                "--openapi",
                str(full_out),
                "--out",
                str(sdk_dir),
            )
        )
        assert res["ok"] is True
        assert (sdk_dir / expected_file).is_file()
        if target == "python":
            ast.parse((sdk_dir / "models.py").read_text(encoding="utf-8"))
            ast.parse((sdk_dir / "client.py").read_text(encoding="utf-8"))

    # Verify generate-client thin alias produces identical output to generate-sdk
    alias_dir = tmp_path / "sdk-python-alias"
    alias_res = _parse_json_stdout(
        _run_cli(
            "generate-client",
            "--target",
            "python",
            "--openapi",
            str(full_out),
            "--out",
            str(alias_dir),
        )
    )
    assert alias_res["ok"] is True
    assert (alias_dir / "client.py").read_text(encoding="utf-8") == (
        tmp_path / "sdk-python" / "client.py"
    ).read_text(encoding="utf-8")
    assert (alias_dir / "models.py").read_text(encoding="utf-8") == (
        tmp_path / "sdk-python" / "models.py"
    ).read_text(encoding="utf-8")


def test_backup_restore_check_mfa_migrate_and_health_check(tmp_path: Path) -> None:
    # Backup dry-run writes plan + manifest with checksums
    backup_dir = tmp_path / "backup-out"
    backup_res = _parse_json_stdout(_run_cli("backup", "--out", str(backup_dir), "--dry-run"))
    assert backup_res["ok"] is True
    assert backup_res["dry_run"] is True
    assert (backup_dir / "backup-manifest.json").is_file()

    # Restore-check validates checksums and refuses live DB path
    rc_ok = _parse_json_stdout(
        _run_cli("restore-check", "--backup-dir", str(backup_dir), "--dry-run")
    )
    assert rc_ok["ok"] is True
    assert rc_ok["verified_files"] == 1

    refuse_live = _run_cli(
        "restore-check",
        "--backup-dir",
        str(backup_dir),
        "--target",
        "/var/lib/postgresql/data",
        "--dry-run",
    )
    assert refuse_live.returncode == 1

    # Tamper backed-up plan and verify checksum mismatch fails
    (backup_dir / "backup-plan.json").write_text('{"tampered": true}\n', encoding="utf-8")
    tampered = _run_cli("restore-check", "--backup-dir", str(backup_dir), "--dry-run")
    assert tampered.returncode == 1

    # enroll-admin-mfa writes Base32 + otpauth:// URI to file, never stdout/stderr
    mfa_out = tmp_path / "admin-mfa.json"
    mfa_proc = _run_cli(
        "enroll-admin-mfa",
        "--user-id",
        "admin-01",
        "--issuer",
        "BackendPlatform",
        "--out",
        str(mfa_out),
    )
    mfa_res = _parse_json_stdout(mfa_proc)
    assert mfa_res["secret_printed"] is False
    mfa_file_data = json.loads(mfa_out.read_text(encoding="utf-8"))
    assert mfa_file_data["provisioning_uri"].startswith("otpauth://totp/")
    assert len(mfa_file_data["secret_base32"]) >= 16
    assert mfa_file_data["secret_base32"] not in mfa_proc.stdout
    assert mfa_file_data["secret_base32"] not in mfa_proc.stderr
    assert "otpauth://" not in mfa_proc.stdout
    assert "otpauth://" not in mfa_proc.stderr

    # migrate upgrades temp SQLite DB to head
    sqlite_path = tmp_path / "cli_migrate.db"
    db_url = f"sqlite+aiosqlite:///{sqlite_path.as_posix()}"
    mig_res = _parse_json_stdout(_run_cli("migrate", "--db-url", db_url, "--target", "head"))
    assert mig_res["ok"] is True
    with sqlite3.connect(sqlite_path) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version").fetchone()
    assert row is not None and row[0]

    # health-check --in-process verifies live & ready probes
    hc_res = _parse_json_stdout(_run_cli("health-check", "--in-process"))
    assert hc_res["ok"] is True
    assert hc_res["checks"]["/api/v1/health/live"]["status"] == 200
    assert hc_res["checks"]["/api/v1/health/ready"]["status"] == 200
