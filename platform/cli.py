#!/usr/bin/env python3
"""Backend Core Platform CLI (STAGE 20 + V5 Doctor, SDK Generator & Admin MFA Helper).

Run via the repository virtual environment:
    .venv\\Scripts\\python.exe platform/cli.py <command> [options]

Import roots are `platform/src` and `platform/packages` so stdlib `platform` is never shadowed.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import importlib.metadata
import json
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# Resolve platform paths cleanly and ensure stdlib `platform` is never shadowed.
PLATFORM_DIR = Path(__file__).resolve().parent
REPO_ROOT = PLATFORM_DIR.parent
SRC_DIR = PLATFORM_DIR / "src"
PACKAGES_DIR = PLATFORM_DIR / "packages"
TEMPLATES_APP_DIR = PLATFORM_DIR / "templates" / "app"
NGINX_DEFAULT_DIR = PLATFORM_DIR / "infrastructure" / "nginx"
COMPOSE_DEFAULT_FILE = PLATFORM_DIR / "compose.yaml"
ALEMBIC_DEFAULT_INI = REPO_ROOT / "alembic.ini"

_platform_dir_str = str(PLATFORM_DIR)
if _platform_dir_str in sys.path:
    sys.path.remove(_platform_dir_str)
for _import_root in (SRC_DIR, PACKAGES_DIR):
    _root_str = str(_import_root)
    if _root_str not in sys.path:
        sys.path.insert(0, _root_str)

import platform as stdlib_platform  # noqa: E402

import httpx  # noqa: E402
import yaml  # noqa: E402
from alembic import command as alembic_command  # noqa: E402
from alembic.config import Config as AlembicConfig  # noqa: E402

from configuration.loader import load_settings  # noqa: E402
from configuration.settings import SECRET_FIELDS, Settings  # noqa: E402
from core.main import create_app  # noqa: E402
from platform_core.errors import (  # noqa: E402
    ConfigError,
    ProductionGuardrailError,
    SecretConflictError,
    StartupError,
)
from platform_identity.jwt_keys import generate_rsa_keypair_pem  # noqa: E402
from platform_identity.totp import build_cli_totp_enrollment  # noqa: E402
from registry.bootstrap import (  # noqa: E402
    FULL_PLATFORM_MODULE_IDS,
    WAVE4_MODULE_IDS,
    build_full_platform_registry,
)
from registry.manifest import ModuleManifest  # noqa: E402

CLI_VERSION = "4.0.0"
APP_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")
REVISION_PATTERN = re.compile(r"^[A-Za-z0-9_@+\-:.]+$")
STANZA_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
SAFE_IDENT_PATTERN = re.compile(r"[^a-zA-Z0-9_]+")
RESERVED_APP_IDS = frozenset({"con", "prn", "aux", "nul", "com1", "lpt1"})
DEFAULT_LIVE_PGDATA = "/var/lib/postgresql/data"
REQUIRED_CORE_PACKAGES: tuple[str, ...] = (
    "fastapi",
    "pydantic",
    "pydantic-settings",
    "sqlalchemy",
    "alembic",
    "aiosqlite",
    "httpx",
    "argon2-cffi",
    "pyjwt",
    "redis",
    "pyotp",
    "pyyaml",
    "prometheus-client",
    "jsonschema",
    "uvicorn",
)
TEMPLATE_OUTPUT_NAMES: dict[str, str] = {
    "env.example.tmpl": ".env.example",
}
_TS_RESERVED = frozenset(
    {"class", "default", "delete", "export", "from", "function", "import", "in", "new", "return"}
)
_DART_RESERVED = frozenset(
    {"class", "default", "enum", "extends", "final", "in", "is", "new", "return", "switch", "var"}
)
_PY_RESERVED = frozenset(
    {
        "and",
        "as",
        "async",
        "await",
        "class",
        "def",
        "del",
        "elif",
        "else",
        "except",
        "for",
        "from",
        "global",
        "if",
        "import",
        "in",
        "is",
        "lambda",
        "none",
        "not",
        "or",
        "pass",
        "return",
        "try",
        "while",
        "with",
        "yield",
        "None",
        "True",
        "False",
    }
)


class CliError(RuntimeError):
    """Structured CLI error mapped to a clean non-zero exit code."""

    def __init__(self, message: str, *, exit_code: int = 1, code: str = "CLI_ERROR") -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _emit_json(payload: dict[str, Any] | list[Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False))


def _write_text_atomic(target: Path, content: str, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _write_bytes_atomic(target: Path, content: bytes, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _write_json_atomic(target: Path, data: Any, *, sort_keys: bool = False) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=sort_keys) + "\n"
    _write_text_atomic(target, text)


def _validate_app_id(app_id: str) -> str:
    cleaned = app_id.strip()
    if (
        ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or cleaned.lower() in RESERVED_APP_IDS
        or not APP_ID_PATTERN.match(cleaned)
    ):
        raise CliError(
            f"Invalid app_id '{app_id}'. Expected lowercase slug matching "
            f"{APP_ID_PATTERN.pattern} without path separators.",
            exit_code=2,
            code="INVALID_APP_ID",
        )
    return cleaned


def _get_platform_manifests() -> dict[str, ModuleManifest]:
    registry = build_full_platform_registry(enabled_modules=FULL_PLATFORM_MODULE_IDS)
    manifests: dict[str, ModuleManifest] = {}
    for mod_id in registry.registered_ids:
        manifest = registry.get(mod_id)
        if manifest is not None:
            manifests[mod_id] = manifest
    return manifests


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _redact_db_url(db_url: str) -> str:
    try:
        parsed = urlsplit(db_url)
    except ValueError:
        return "<redacted-db-url>"
    if not parsed.password:
        return db_url
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    user = parsed.username or ""
    netloc = f"{user}:***@{host}" if user else f"***@{host}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _parse_env_file(env_path: Path) -> dict[str, str]:
    if not env_path.is_file():
        raise CliError(f"Env file not found: {env_path}", exit_code=2, code="ENV_FILE_MISSING")
    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise CliError("Malformed line in env file (missing '=').", exit_code=2)
        key, val = line.split("=", 1)
        clean_key = key.strip()
        if not clean_key:
            raise CliError("Malformed line in env file (empty key).", exit_code=2)
        clean_val = val.strip()
        if len(clean_val) >= 2 and clean_val[0] == clean_val[-1] and clean_val[0] in {"'", '"'}:
            clean_val = clean_val[1:-1]
        values[clean_key] = clean_val
    return values


def _is_subpath(candidate: Path, parent: Path) -> bool:
    try:
        candidate.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _render_template(text: str, replacements: dict[str, str]) -> str:
    out = text
    for key, value in replacements.items():
        out = out.replace(f"{{{{{key}}}}}", value)
    return out


def _read_app_manifest(app_dir: Path) -> tuple[Path, dict[str, Any]]:
    manifest_path = app_dir.resolve() / "app.json"
    if not manifest_path.is_file():
        raise CliError(
            f"App manifest not found: {manifest_path}",
            exit_code=2,
            code="MANIFEST_MISSING",
        )
    try:
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"Failed to parse {manifest_path.name}: {exc}", exit_code=2) from exc
    if not isinstance(parsed, dict):
        raise CliError("App manifest must be a JSON object.", exit_code=2)
    return manifest_path, parsed


def _check_live_db_path(candidate: Path) -> str | None:
    raw_norm = str(candidate).replace("\\", "/").rstrip("/").lower()
    resolved_norm = str(candidate.resolve()).replace("\\", "/").rstrip("/").lower()
    resolved_no_drive = re.sub(r"^[a-z]:", "", resolved_norm)
    if resolved_norm == "" or candidate.resolve() == Path(candidate.resolve().anchor):
        return "Target path cannot be the filesystem root."
    forbidden_roots = [DEFAULT_LIVE_PGDATA]
    live_env = os.environ.get("LIVE_PGDATA", "").strip()
    if live_env:
        forbidden_roots.append(live_env)
    candidates_to_check = (raw_norm, resolved_norm, resolved_no_drive)
    for raw_root in forbidden_roots:
        norm_root = raw_root.replace("\\", "/").rstrip("/").lower()
        root_no_drive = re.sub(r"^[a-z]:", "", norm_root)
        for check_path in candidates_to_check:
            for root_variant in (norm_root, root_no_drive):
                if not root_variant:
                    continue
                if check_path == root_variant or check_path.startswith(f"{root_variant}/"):
                    return f"Refusing live database path '{raw_root}'."
    if (candidate / "PG_VERSION").is_file() and (candidate / "pg_wal").is_dir():
        return "Target directory looks like a live PostgreSQL data directory."
    for env_key in ("DATABASE_URL", "DB_URL"):
        raw_url = os.environ.get(env_key, "").strip()
        if raw_url.startswith("sqlite"):
            parsed = urlsplit(raw_url)
            db_path_str = parsed.path.lstrip("/") if os.name == "nt" else parsed.path
            if db_path_str:
                live_file = Path(db_path_str).resolve()
                if candidate.resolve() == live_file:
                    return f"Target matches active SQLite database from {env_key}."
    return None


def _handle_create_app(args: argparse.Namespace) -> int:
    app_id = _validate_app_id(args.app_id)
    out_dir = Path(args.out).resolve()
    if _is_subpath(out_dir, TEMPLATES_APP_DIR):
        raise CliError("Output directory cannot be inside platform/templates.", exit_code=2)
    if out_dir.exists() and not out_dir.is_dir():
        raise CliError(f"Output path exists and is not a directory: {out_dir}", exit_code=2)
    if out_dir.is_dir() and any(out_dir.iterdir()):
        raise CliError(f"Output directory is not empty: {out_dir}", exit_code=2)
    if not TEMPLATES_APP_DIR.is_dir():
        raise CliError(f"App template directory missing: {TEMPLATES_APP_DIR}", exit_code=2)

    manifests = _get_platform_manifests()
    raw_modules = args.modules or "core"
    requested = [m.strip() for m in raw_modules.split(",") if m.strip()]
    if "core" not in requested:
        requested.insert(0, "core")
    selected = list(dict.fromkeys(requested))
    unknown = sorted(set(selected) - set(manifests.keys()))
    if unknown:
        raise CliError(f"Unknown module(s): {', '.join(unknown)}.", exit_code=2)

    registry = build_full_platform_registry(enabled_modules=selected)
    try:
        registry.resolve_order(tuple(selected))
    except StartupError as exc:
        raise CliError(str(exc), exit_code=2, code="MODULE_DEPENDENCY_ERROR") from exc

    created_at = _utc_now_iso()
    replacements = {
        "APP_ID": app_id,
        "VERSION": CLI_VERSION,
        "MODULES_JSON": json.dumps(selected),
        "MODULES_CSV": ",".join(selected),
        "CREATED_AT_UTC": created_at,
        "PLATFORM_ROOT": str(PLATFORM_DIR.resolve()),
        "PLATFORM_ROOT_POSIX": PLATFORM_DIR.resolve().as_posix(),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    files_created: list[str] = []
    for tmpl_path in sorted(TEMPLATES_APP_DIR.iterdir()):
        if not tmpl_path.is_file() or not tmpl_path.name.endswith(".tmpl"):
            continue
        out_name = TEMPLATE_OUTPUT_NAMES.get(tmpl_path.name, tmpl_path.name.removesuffix(".tmpl"))
        rendered = _render_template(tmpl_path.read_text(encoding="utf-8"), replacements)
        _write_text_atomic(out_dir / out_name, rendered)
        files_created.append(out_name)

    _emit_json(
        {
            "ok": True,
            "app_id": app_id,
            "path": str(out_dir),
            "enabled_modules": selected,
            "files_created": files_created,
        }
    )
    return 0


def _handle_list_apps(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise CliError(f"Apps root directory not found: {root}", exit_code=2)
    apps: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        manifest_path = entry / "app.json"
        if not entry.is_dir() or not manifest_path.is_file():
            continue
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and "app_id" in data:
            apps.append(
                {
                    "app_id": data.get("app_id"),
                    "version": data.get("version"),
                    "enabled_modules": data.get("enabled_modules", []),
                    "path": str(entry),
                }
            )
    _emit_json({"root": str(root), "count": len(apps), "apps": apps})
    return 0


def _handle_list_modules(args: argparse.Namespace) -> int:
    manifests = _get_platform_manifests()
    rows: list[dict[str, Any]] = []
    for mod_id in FULL_PLATFORM_MODULE_IDS:
        manifest = manifests.get(mod_id)
        if manifest is None:
            continue
        rows.append(
            {
                "module_id": manifest.module_id,
                "version": manifest.version,
                "dependencies": list(manifest.dependencies),
                "default_enabled": manifest.module_id in WAVE4_MODULE_IDS,
                "required_secrets": list(manifest.required_secrets),
                "permissions_count": len(manifest.permissions),
                "migrations_count": len(manifest.migrations),
            }
        )
    if args.format == "table":
        print(f"{'MODULE':<16} {'VERSION':<8} {'DEFAULT':<8} {'DEPENDENCIES'}")
        print("-" * 68)
        for row in rows:
            deps = ", ".join(row["dependencies"]) or "-"
            default_flag = "yes" if row["default_enabled"] else "no"
            print(f"{row['module_id']:<16} {row['version']:<8} {default_flag:<8} {deps}")
        return 0
    _emit_json({"count": len(rows), "modules": rows})
    return 0


def _handle_enable_module(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir)
    module_id = args.module_id.strip()
    manifests = _get_platform_manifests()
    if module_id not in manifests:
        raise CliError(f"Unknown module '{module_id}'.", exit_code=2)

    manifest_path, data = _read_app_manifest(app_dir)
    enabled = [str(m) for m in data.get("enabled_modules", ["core"])]
    if "core" not in enabled:
        enabled.insert(0, "core")
    disabled = [str(m) for m in data.get("disabled_modules", [])]

    target = manifests[module_id]
    missing_deps = [dep for dep in target.dependencies if dep not in enabled]
    if missing_deps:
        raise CliError(
            f"Cannot enable '{module_id}': missing required dependency module(s): "
            f"{', '.join(missing_deps)}.",
            exit_code=1,
            code="MISSING_DEPENDENCY",
        )

    changed = module_id not in enabled
    if changed:
        enabled.append(module_id)
    disabled = [m for m in disabled if m != module_id]
    data["enabled_modules"] = list(dict.fromkeys(enabled))
    data["disabled_modules"] = list(dict.fromkeys(disabled))
    _write_json_atomic(manifest_path, data)
    _emit_json(
        {
            "ok": True,
            "module_id": module_id,
            "changed": changed,
            "enabled_modules": data["enabled_modules"],
            "disabled_modules": data["disabled_modules"],
        }
    )
    return 0


def _handle_disable_module(args: argparse.Namespace) -> int:
    app_dir = Path(args.app_dir)
    module_id = args.module_id.strip()
    if module_id == "core":
        raise CliError(
            "Module 'core' cannot be disabled.",
            exit_code=1,
            code="CORE_REQUIRED",
        )

    manifests = _get_platform_manifests()
    manifest_path, data = _read_app_manifest(app_dir)
    enabled = [str(m) for m in data.get("enabled_modules", ["core"])]
    disabled = [str(m) for m in data.get("disabled_modules", [])]

    dependents = sorted(
        active
        for active in enabled
        if active != module_id
        and active in manifests
        and module_id in manifests[active].dependencies
    )
    if dependents:
        raise CliError(
            f"Cannot disable '{module_id}': still required by active module(s): "
            f"{', '.join(dependents)}.",
            exit_code=1,
            code="MODULE_IN_USE",
        )

    changed = module_id in enabled
    enabled = [m for m in enabled if m != module_id]
    if "core" not in enabled:
        enabled.insert(0, "core")
    if module_id not in disabled:
        disabled.append(module_id)
    data["enabled_modules"] = list(dict.fromkeys(enabled))
    data["disabled_modules"] = list(dict.fromkeys(disabled))
    _write_json_atomic(manifest_path, data)
    _emit_json(
        {
            "ok": True,
            "module_id": module_id,
            "changed": changed,
            "data_deleted": False,
            "enabled_modules": data["enabled_modules"],
            "disabled_modules": data["disabled_modules"],
        }
    )
    return 0


def _validate_env_mapping(env_path: Path, env_override: str | None) -> Settings:
    parsed = _parse_env_file(env_path)
    if env_override:
        normalized = "development" if env_override == "local" else env_override
        parsed["ENVIRONMENT"] = normalized
    return load_settings(env=parsed)


def _handle_validate_config(args: argparse.Namespace) -> int:
    env_path = Path(args.env_file).resolve()
    try:
        settings = _validate_env_mapping(env_path, args.env)
    except (ConfigError, ProductionGuardrailError, SecretConflictError) as exc:
        raise CliError(
            f"Configuration validation failed: {exc}",
            exit_code=1,
            code=getattr(exc, "code", "CONFIG_INVALID"),
        ) from exc

    configured_secret_names = sorted(
        env_name
        for field_name, env_name in SECRET_FIELDS.items()
        if settings.get_secret_value(field_name) is not None
    )
    _emit_json(
        {
            "ok": True,
            "env_file": str(env_path),
            "config": settings.to_public_config_dict(),
            "secrets_present": configured_secret_names,
            "deprecation_warnings": list(settings.deprecation_warnings),
        }
    )
    return 0


def _handle_generate_secrets(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).resolve()
    key_size = int(args.key_size)
    if key_size < 2048:
        raise CliError("RSA key size must be >= 2048.", exit_code=2)

    file_names = (
        "jwt_private_key.pem",
        "jwt_public_key.pem",
        "session_secret",
        "csrf_secret",
        "otp_secret",
        "storage_signing_secret",
        "encryption_master_key",
        "secrets.env.template",
    )
    if out_dir.exists() and not args.force:
        existing = [name for name in file_names if (out_dir / name).exists()]
        if existing:
            raise CliError(
                f"Refusing to overwrite existing secret file(s): {', '.join(existing)}. "
                "Use --force to overwrite.",
                exit_code=1,
                code="SECRETS_EXIST",
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(out_dir, 0o700)

    private_pem, public_pem = generate_rsa_keypair_pem(key_size=key_size)
    generated_bytes: dict[str, bytes] = {
        "jwt_private_key.pem": private_pem,
        "jwt_public_key.pem": public_pem,
        "session_secret": (secrets.token_urlsafe(48) + "\n").encode("ascii"),
        "csrf_secret": (secrets.token_urlsafe(32) + "\n").encode("ascii"),
        "otp_secret": (secrets.token_urlsafe(32) + "\n").encode("ascii"),
        "storage_signing_secret": (secrets.token_urlsafe(48) + "\n").encode("ascii"),
        "encryption_master_key": (
            base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii") + "\n"
        ).encode("ascii"),
    }
    for name, content in generated_bytes.items():
        mode = 0o644 if name == "jwt_public_key.pem" else 0o600
        _write_bytes_atomic(out_dir / name, content, mode=mode)

    env_template_lines = [
        "# Generated *_FILE secret placeholders (no raw secret values stored here).",
        f"JWT_PRIVATE_KEY_FILE={(out_dir / 'jwt_private_key.pem').as_posix()}",
        f"JWT_PUBLIC_KEY_FILE={(out_dir / 'jwt_public_key.pem').as_posix()}",
        f"SESSION_SECRET_FILE={(out_dir / 'session_secret').as_posix()}",
        f"CSRF_SECRET_FILE={(out_dir / 'csrf_secret').as_posix()}",
        f"OTP_SECRET_FILE={(out_dir / 'otp_secret').as_posix()}",
        f"STORAGE_SIGNING_SECRET_FILE={(out_dir / 'storage_signing_secret').as_posix()}",
        f"ENCRYPTION_MASTER_KEY_FILE={(out_dir / 'encryption_master_key').as_posix()}",
    ]
    _write_text_atomic(out_dir / "secrets.env.template", "\n".join(env_template_lines) + "\n")

    # Never emit raw secret values or PEM material to stdout or stderr.
    _emit_json(
        {
            "ok": True,
            "out_dir": str(out_dir),
            "key_size": key_size,
            "files_written": [
                {"name": name, "bytes": len(content)} for name, content in generated_bytes.items()
            ],
            "env_template": "secrets.env.template",
            "secrets_printed": False,
        }
    )
    return 0


def _handle_migrate(args: argparse.Namespace) -> int:
    target = args.target.strip()
    if not REVISION_PATTERN.match(target):
        raise CliError(f"Invalid Alembic target revision '{target}'.", exit_code=2)
    db_url = args.db_url.strip()
    if not db_url:
        raise CliError("--db-url must be non-empty.", exit_code=2)
    alembic_ini = Path(args.alembic_ini).resolve()
    if not alembic_ini.is_file():
        raise CliError(f"alembic.ini not found: {alembic_ini}", exit_code=2)

    cfg = AlembicConfig(str(alembic_ini))
    # Escape '%' for ConfigParser interpolation inside alembic.ini options.
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    alembic_command.upgrade(cfg, target)
    _emit_json(
        {
            "ok": True,
            "target": target,
            "db_url": _redact_db_url(db_url),
            "alembic_ini": str(alembic_ini),
        }
    )
    return 0


async def _run_health_checks(*, base_url: str | None, timeout: float) -> dict[str, Any]:
    endpoints = ("/api/v1/health/live", "/api/v1/health/ready")
    results: dict[str, Any] = {}
    all_ok = True

    if base_url is None:
        app = create_app(settings=Settings(app_id="health-check", environment="development"))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://inprocess",
            timeout=timeout,
            follow_redirects=False,
        ) as client:
            for endpoint in endpoints:
                resp = await client.get(endpoint)
                body = (
                    resp.json()
                    if "application/json" in resp.headers.get("content-type", "")
                    else {}
                )
                ok = resp.status_code == 200 and isinstance(body, dict) and body.get("ok") is True
                results[endpoint] = {"status": resp.status_code, "ok": ok}
                all_ok = all_ok and ok
    else:
        async with httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            follow_redirects=False,
        ) as client:
            for endpoint in endpoints:
                try:
                    resp = await client.get(endpoint)
                    body = (
                        resp.json()
                        if "application/json" in resp.headers.get("content-type", "")
                        else {}
                    )
                    ok = (
                        resp.status_code == 200
                        and isinstance(body, dict)
                        and body.get("ok") is True
                    )
                    results[endpoint] = {"status": resp.status_code, "ok": ok}
                except httpx.HTTPError as exc:
                    results[endpoint] = {"status": None, "ok": False, "error": type(exc).__name__}
                    ok = False
                all_ok = all_ok and ok

    return {"ok": all_ok, "mode": "in-process" if base_url is None else "http", "checks": results}


def _handle_health_check(args: argparse.Namespace) -> int:
    if bool(args.url) == bool(args.in_process):
        raise CliError("Specify exactly one of --url <base_url> or --in-process.", exit_code=2)
    summary = asyncio.run(
        _run_health_checks(base_url=args.url, timeout=float(args.timeout))
    )
    _emit_json(summary)
    return 0 if summary["ok"] else 1


def _handle_backup(args: argparse.Namespace) -> int:
    stanza = args.stanza.strip()
    if not STANZA_PATTERN.match(stanza):
        raise CliError(f"Invalid pgBackRest stanza '{stanza}'.", exit_code=2)
    backup_type = args.backup_type
    out_dir = Path(args.out).resolve()
    live_error = _check_live_db_path(out_dir)
    if live_error:
        raise CliError(live_error, exit_code=1, code="UNSAFE_BACKUP_PATH")

    cmd = (
        ["pgbackrest", f"--stanza={stanza}", "check"]
        if backup_type == "verify"
        else ["pgbackrest", f"--stanza={stanza}", f"--type={backup_type}", "backup"]
    )
    dry_run = not args.no_dry_run
    out_dir.mkdir(parents=True, exist_ok=True)
    plan = {
        "schema_version": 1,
        "created_at_utc": _utc_now_iso(),
        "stanza": stanza,
        "backup_type": backup_type,
        "dry_run": dry_run,
        "command": cmd,
        "script_ref": "platform/infrastructure/backup/backup.sh",
        "files": [],
    }
    plan_path = out_dir / "backup-plan.json"
    _write_json_atomic(plan_path, plan, sort_keys=True)
    manifest = {
        "schema_version": 1,
        "created_at_utc": plan["created_at_utc"],
        "stanza": stanza,
        "backup_type": backup_type,
        "dry_run": dry_run,
        "files": {plan_path.name: _sha256_file(plan_path)},
    }
    manifest_path = out_dir / "backup-manifest.json"
    _write_json_atomic(manifest_path, manifest, sort_keys=True)

    if not dry_run and shutil.which("pgbackrest") is None:
        _emit_json(
            {
                "ok": False,
                "status": "EXTERNAL_VERIFICATION_REQUIRED",
                "reason": "pgbackrest binary not found in PATH.",
                "plan_path": str(plan_path),
                "manifest_path": str(manifest_path),
            }
        )
        return 1

    _emit_json(
        {
            "ok": True,
            "dry_run": dry_run,
            "stanza": stanza,
            "backup_type": backup_type,
            "command": cmd,
            "plan_path": str(plan_path),
            "manifest_path": str(manifest_path),
        }
    )
    return 0


def _handle_restore_check(args: argparse.Namespace) -> int:
    backup_dir = Path(args.backup_dir).resolve()
    backup_live_error = _check_live_db_path(backup_dir)
    if backup_live_error:
        raise CliError(backup_live_error, exit_code=1, code="UNSAFE_RESTORE_PATH")
    if args.target:
        target_live_error = _check_live_db_path(Path(args.target))
        if target_live_error:
            raise CliError(target_live_error, exit_code=1, code="UNSAFE_RESTORE_PATH")
    if not backup_dir.is_dir():
        raise CliError(f"Backup directory not found: {backup_dir}", exit_code=2)

    dry_run = not args.no_dry_run
    manifest_path = backup_dir / "backup-manifest.json"
    checksum_errors: list[str] = []
    verified_files = 0
    manifest_present = manifest_path.is_file()
    if manifest_present:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CliError(f"Invalid backup-manifest.json: {exc}", exit_code=1) from exc
        files_map = manifest.get("files") if isinstance(manifest, dict) else None
        if not isinstance(files_map, dict):
            raise CliError("backup-manifest.json must contain a 'files' object.", exit_code=1)
        for rel_name, expected_sha in files_map.items():
            file_path = (backup_dir / str(rel_name)).resolve()
            if not _is_subpath(file_path, backup_dir):
                checksum_errors.append(f"Unsafe manifest path: {rel_name}")
                continue
            if not file_path.is_file():
                checksum_errors.append(f"Missing backup file: {rel_name}")
                continue
            actual_sha = _sha256_file(file_path)
            if actual_sha != str(expected_sha):
                checksum_errors.append(f"Checksum mismatch for {rel_name}")
            else:
                verified_files += 1
    elif not any(backup_dir.iterdir()):
        checksum_errors.append("Backup directory is empty.")

    ok = len(checksum_errors) == 0
    _emit_json(
        {
            "ok": ok,
            "dry_run": dry_run,
            "backup_dir": str(backup_dir),
            "manifest_present": manifest_present,
            "verified_files": verified_files,
            "checksum_errors": checksum_errors,
            "isolated_network_required": True,
            "mock_mode": True,
            "sandbox_mode": True,
            "script_ref": "platform/infrastructure/backup/restore-check.sh",
        }
    )
    return 0 if ok else 1


def _handle_enroll_admin_mfa(args: argparse.Namespace) -> int:
    user_id = args.user_id.strip()
    issuer = args.issuer.strip()
    out_file = Path(args.out).resolve()
    if not user_id or not issuer:
        raise CliError("--user-id and --issuer must be non-empty.", exit_code=2)
    if out_file.exists() and not args.force:
        raise CliError(
            f"Refusing to overwrite existing MFA enrollment file: {out_file}. Use --force.",
            exit_code=1,
            code="MFA_FILE_EXISTS",
        )

    enrollment = build_cli_totp_enrollment(account_name=user_id, issuer_name=issuer)
    payload = {
        "user_id": user_id,
        "issuer": issuer,
        "secret_base32": enrollment.secret_base32,
        "provisioning_uri": enrollment.provisioning_uri,
        "created_at_utc": _utc_now_iso(),
        "warning": "Out-of-band CLI enrollment only; NEVER return over HTTP APIs (D-08).",
    }
    _write_text_atomic(
        out_file,
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        mode=0o600,
    )
    # Never print raw Base32 secret or otpauth:// URI to stdout or stderr.
    _emit_json(
        {
            "ok": True,
            "user_id": user_id,
            "issuer": issuer,
            "out_file": str(out_file),
            "secret_printed": False,
        }
    )
    return 0


def _scan_nginx_cors(nginx_dir: Path) -> list[str]:
    hits: list[str] = []
    if not nginx_dir.is_dir():
        return hits
    patterns = ("*.conf", "*.conf.template")
    files: list[Path] = []
    for pat in patterns:
        files.extend(sorted(nginx_dir.rglob(pat)))
    for conf_file in files:
        for line_no, raw_line in enumerate(
            conf_file.read_text(encoding="utf-8").splitlines(),
            start=1,
        ):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            code_part = stripped.split("#", 1)[0]
            if re.search(
                r"\badd_header\s+['\"]?Access-Control-Allow-",
                code_part,
                flags=re.IGNORECASE,
            ):
                hits.append(f"{conf_file.name}:{line_no}")
    return hits


def _scan_compose_port_conflicts(compose_file: Path) -> list[str]:
    if not compose_file.is_file():
        return []
    parsed = yaml.safe_load(compose_file.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        return []
    services = parsed.get("services")
    if not isinstance(services, dict):
        return []
    seen: dict[str, str] = {}
    conflicts: list[str] = []
    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            continue
        for port_entry in svc_cfg.get("ports") or ():
            host_port: str | None = None
            proto = "tcp"
            if isinstance(port_entry, str):
                parts = port_entry.split("/")
                if len(parts) == 2:
                    proto = parts[1].strip().lower()
                tokens = parts[0].split(":")
                if len(tokens) >= 2:
                    host_port = tokens[-2].strip()
            elif isinstance(port_entry, dict) and port_entry.get("published") is not None:
                host_port = str(port_entry["published"]).strip()
                proto = str(port_entry.get("protocol", "tcp")).strip().lower()
            if not host_port or "$" in host_port:
                continue
            key = f"{host_port}/{proto}"
            if key in seen and seen[key] != svc_name:
                conflicts.append(f"port {key} bound by both '{seen[key]}' and '{svc_name}'")
            else:
                seen[key] = str(svc_name)
    return conflicts


def _probe_port_conflicts(raw_ports: str) -> list[str]:
    conflicts: list[str] = []
    for item in raw_ports.split(","):
        cleaned = item.strip()
        if not cleaned:
            continue
        port_num = int(cleaned)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", port_num))
        except OSError:
            conflicts.append(f"127.0.0.1:{port_num} already in use")
        finally:
            sock.close()
    return conflicts


def _handle_doctor(args: argparse.Namespace) -> int:
    checks: list[dict[str, str]] = []

    py_ver = stdlib_platform.python_version()
    py_ok = sys.version_info >= (3, 13)
    checks.append(
        {
            "check": "python_version",
            "status": "pass" if py_ok else "fail",
            "detail": f"Python {py_ver} (stdlib platform unshadowed)",
        }
    )

    missing_pkgs: list[str] = []
    for dist_name in REQUIRED_CORE_PACKAGES:
        try:
            importlib.metadata.version(dist_name)
        except importlib.metadata.PackageNotFoundError:
            missing_pkgs.append(dist_name)
    checks.append(
        {
            "check": "venv_packages",
            "status": "pass" if not missing_pkgs else "fail",
            "detail": (
                f"{len(REQUIRED_CORE_PACKAGES)} core packages installed"
                if not missing_pkgs
                else f"Missing package(s): {', '.join(missing_pkgs)}"
            ),
        }
    )

    env_path = Path(args.env_file).resolve() if args.env_file else None
    if env_path is not None:
        try:
            cfg = _validate_env_mapping(env_path, None)
            checks.append(
                {
                    "check": "config_secrets",
                    "status": "pass",
                    "detail": f"Validated {env_path.name} (env={cfg.environment})",
                }
            )
        except (CliError, ConfigError, ProductionGuardrailError, SecretConflictError) as exc:
            checks.append({"check": "config_secrets", "status": "fail", "detail": str(exc)})
    elif (REPO_ROOT / ".env").is_file():
        try:
            cfg = _validate_env_mapping(REPO_ROOT / ".env", None)
            checks.append(
                {
                    "check": "config_secrets",
                    "status": "pass",
                    "detail": f"Validated .env (env={cfg.environment})",
                }
            )
        except (CliError, ConfigError, ProductionGuardrailError, SecretConflictError) as exc:
            checks.append({"check": "config_secrets", "status": "fail", "detail": str(exc)})
    elif (REPO_ROOT / ".env.example").is_file():
        checks.append(
            {
                "check": "config_secrets",
                "status": "warn",
                "detail": "No .env provided; .env.example template present",
            }
        )
    else:
        checks.append(
            {
                "check": "config_secrets",
                "status": "fail",
                "detail": "Neither --env-file, .env, nor .env.example found",
            }
        )

    nginx_dir = Path(args.nginx_dir).resolve() if args.nginx_dir else NGINX_DEFAULT_DIR
    cors_hits = _scan_nginx_cors(nginx_dir)
    if not nginx_dir.is_dir():
        checks.append(
            {
                "check": "nginx_cors",
                "status": "warn",
                "detail": f"Nginx directory not found: {nginx_dir}",
            }
        )
    elif cors_hits:
        checks.append(
            {
                "check": "nginx_cors",
                "status": "fail",
                "detail": "Duplicate Access-Control-Allow-* header(s) in: "
                + ", ".join(cors_hits),
            }
        )
    else:
        checks.append(
            {
                "check": "nginx_cors",
                "status": "pass",
                "detail": f"No duplicate CORS headers in {nginx_dir.name}",
            }
        )

    compose_file = (
        Path(args.compose_file).resolve() if args.compose_file else COMPOSE_DEFAULT_FILE
    )
    if compose_file.is_file():
        compose_conflicts = _scan_compose_port_conflicts(compose_file)
        checks.append(
            {
                "check": "compose_presence",
                "status": "pass" if not compose_conflicts else "fail",
                "detail": (
                    f"{compose_file.name} present (0 duplicate host ports)"
                    if not compose_conflicts
                    else "; ".join(compose_conflicts)
                ),
            }
        )
    else:
        checks.append(
            {
                "check": "compose_presence",
                "status": "warn",
                "detail": f"Compose file not found: {compose_file}",
            }
        )

    alembic_ok = (
        ALEMBIC_DEFAULT_INI.is_file()
        and (PLATFORM_DIR / "migrations" / "env.py").is_file()
    )
    checks.append(
        {
            "check": "alembic_config",
            "status": "pass" if alembic_ok else "fail",
            "detail": "alembic.ini and migrations/env.py present"
            if alembic_ok
            else "Missing alembic.ini or platform/migrations/env.py",
        }
    )

    if args.ports:
        port_conflicts = _probe_port_conflicts(args.ports)
        checks.append(
            {
                "check": "port_conflicts",
                "status": "pass" if not port_conflicts else "fail",
                "detail": (
                    "Requested ports available on 127.0.0.1"
                    if not port_conflicts
                    else "; ".join(port_conflicts)
                ),
            }
        )

    failed = sum(1 for row in checks if row["status"] == "fail")
    warned = sum(1 for row in checks if row["status"] == "warn")
    if args.json:
        _emit_json({"ok": failed == 0, "failed": failed, "warned": warned, "checks": checks})
    else:
        print(f"{'CHECK':<20} {'STATUS':<8} DETAIL")
        print("-" * 76)
        for row in checks:
            print(f"{row['check']:<20} {row['status'].upper():<8} {row['detail']}")
        print(f"\nSummary: {len(checks) - failed - warned} pass, {warned} warn, {failed} fail")
    return 0 if failed == 0 else 1


def _build_openapi_schema(profile: str) -> dict[str, Any]:
    from administration.router import build_admin_router
    from ai.router import build_ai_router
    from billing.router import build_billing_router
    from bridge.router import build_bridge_router
    from identity.router import build_identity_router
    from knowledge.router import build_knowledge_router
    from mcp.server import McpSettings, build_mcp_router
    from monitoring.router import build_monitoring_router
    from notifications.router import build_notifications_router
    from realtime.router import build_realtime_router
    from storage.router_v4 import build_storage_v4_router
    from storage.router_v41a import build_storage_v41a_router
    from storage.router_v41b import build_storage_v41b_router

    # Lightweight non-executing stubs allow route/schema introspection with zero external deps.
    stub: Any = object()
    app = create_app(
        settings=Settings(app_id="openapi-export", environment="development", enabled_modules=())
    )
    app.include_router(build_identity_router(stub))
    app.include_router(build_admin_router(stub, resolver=stub))
    app.include_router(build_monitoring_router(stub, resolver=stub))
    app.include_router(build_notifications_router(stub, resolver=stub))
    if profile == "full":
        app.include_router(build_storage_v41a_router(stub, resolver=stub))
        app.include_router(build_storage_v41b_router(stub, resolver=stub))
    app.include_router(build_storage_v4_router(stub, resolver=stub))
    app.include_router(build_realtime_router(stub, resolver=stub))
    app.include_router(build_billing_router(stub, resolver=stub))
    app.include_router(build_bridge_router(stub, resolver=stub))
    app.include_router(build_ai_router(stub, resolver=stub))
    app.include_router(build_knowledge_router(stub, resolver=stub))
    if profile == "full":
        mcp_stub: Any = SimpleNamespace(settings=McpSettings(mcp_enabled=True))
        app.include_router(build_mcp_router(mcp_stub, path="/mcp"))

    schema = app.openapi()
    if profile == "v4":
        # Remove V4.1+ additive knowledge list endpoint so v4 profile exports strictly 85 V4 ops.
        knowledge_path = schema.get("paths", {}).get("/api/v1/knowledge/documents")
        if isinstance(knowledge_path, dict):
            knowledge_path.pop("get", None)
            if not knowledge_path:
                schema["paths"].pop("/api/v1/knowledge/documents", None)
    return schema


def _handle_generate_openapi(args: argparse.Namespace) -> int:
    profile = args.profile
    out_file = Path(args.out).resolve()
    schema = _build_openapi_schema(profile)
    _write_json_atomic(out_file, schema, sort_keys=True)
    op_count = sum(
        1
        for path_item in schema.get("paths", {}).values()
        if isinstance(path_item, dict)
        for op in path_item.values()
        if isinstance(op, dict) and isinstance(op.get("operationId"), str)
    )
    _emit_json(
        {
            "ok": True,
            "profile": profile,
            "openapi_version": schema.get("openapi"),
            "paths": len(schema.get("paths", {})),
            "operations": op_count,
            "schemas": len(schema.get("components", {}).get("schemas", {})),
            "out": str(out_file),
        }
    )
    return 0


def _to_pascal(raw: str) -> str:
    parts = [p for p in SAFE_IDENT_PATTERN.split(raw) if p]
    if not parts:
        return "Model"
    name = "".join(p[0].upper() + p[1:] for p in parts)
    return f"M{name}" if name[0].isdigit() else name


def _to_camel(raw: str) -> str:
    pascal = _to_pascal(raw)
    return pascal[0].lower() + pascal[1:] if pascal else "field"


def _to_snake(raw: str) -> str:
    step1 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    cleaned = SAFE_IDENT_PATTERN.sub("_", step1).strip("_").lower()
    if not cleaned:
        return "field"
    return f"f_{cleaned}" if cleaned[0].isdigit() else cleaned


def _escape_ident(name: str, reserved: frozenset[str]) -> str:
    return f"{name}_" if name in reserved else name


def _extract_ref_name(ref: str) -> str:
    return _to_pascal(ref.rsplit("/", 1)[-1])


def _unwrap_nullable_variant(variants: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, bool]:
    non_null = [v for v in variants if v.get("type") != "null"]
    is_null = len(non_null) < len(variants)
    if len(non_null) == 1:
        return non_null[0], is_null
    return None, is_null


def _ts_type(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return _extract_ref_name(str(schema["$ref"]))
    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        single, is_null = _unwrap_nullable_variant(schema["anyOf"])
        if single is not None:
            inner = _ts_type(single)
            return f"{inner} | null" if is_null else inner
        return " | ".join(dict.fromkeys(_ts_type(v) for v in schema["anyOf"]))
    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        single, is_null = _unwrap_nullable_variant(schema["oneOf"])
        if single is not None:
            inner = _ts_type(single)
            return f"{inner} | null" if is_null else inner
        return " | ".join(dict.fromkeys(_ts_type(v) for v in schema["oneOf"]))
    if "enum" in schema and isinstance(schema["enum"], list):
        return " | ".join(json.dumps(v) for v in schema["enum"])
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        base = " | ".join(_ts_type({**schema, "type": t}) for t in non_null) or "unknown"
        return f"{base} | null" if "null" in raw_type else base
    if raw_type == "string":
        return "string"
    if raw_type in {"integer", "number"}:
        return "number"
    if raw_type == "boolean":
        return "boolean"
    if raw_type == "array":
        items = schema.get("items")
        inner = _ts_type(items) if isinstance(items, dict) else "unknown"
        return f"Array<{inner}>"
    if raw_type == "object" or "properties" in schema:
        return "Record<string, unknown>"
    return "unknown"


def _dart_type(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return _extract_ref_name(str(schema["$ref"]))
    for key in ("anyOf", "oneOf"):
        if key in schema and isinstance(schema[key], list):
            single, is_null = _unwrap_nullable_variant(schema[key])
            if single is not None:
                base = _dart_type(single)
                if not is_null or base == "dynamic" or base.endswith("?"):
                    return base
                return f"{base}?"
            return "dynamic"
    raw_type = schema.get("type")
    nullable = False
    if isinstance(raw_type, list):
        nullable = "null" in raw_type
        non_null = [t for t in raw_type if t != "null"]
        raw_type = non_null[0] if len(non_null) == 1 else "dynamic"
    if raw_type == "string":
        base = "String"
    elif raw_type == "integer":
        base = "int"
    elif raw_type == "number":
        base = "double"
    elif raw_type == "boolean":
        base = "bool"
    elif raw_type == "array":
        items = schema.get("items")
        inner = _dart_type(items) if isinstance(items, dict) else "dynamic"
        base = f"List<{inner}>"
    elif raw_type == "object" or "properties" in schema:
        base = "Map<String, dynamic>"
    else:
        return "dynamic"
    return f"{base}?" if nullable else base


def _py_type(schema: dict[str, Any]) -> str:
    if "$ref" in schema:
        return f'"{_extract_ref_name(str(schema["$ref"]))}"'
    for key in ("anyOf", "oneOf"):
        if key in schema and isinstance(schema[key], list):
            single, is_null = _unwrap_nullable_variant(schema[key])
            if single is not None:
                inner = _py_type(single)
                return f"{inner} | None" if is_null else inner
            return "Any"
    if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
        lits = ", ".join(repr(v) for v in schema["enum"])
        return f"Literal[{lits}]"
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [t for t in raw_type if t != "null"]
        inner = _py_type({**schema, "type": non_null[0]}) if len(non_null) == 1 else "Any"
        return f"{inner} | None" if "null" in raw_type else inner
    if raw_type == "string":
        return "str"
    if raw_type == "integer":
        return "int"
    if raw_type == "number":
        return "float"
    if raw_type == "boolean":
        return "bool"
    if raw_type == "array":
        items = schema.get("items")
        inner = _py_type(items) if isinstance(items, dict) else "Any"
        return f"list[{inner}]"
    if raw_type == "object" or "properties" in schema:
        return "dict[str, Any]"
    return "Any"


def _iter_operations(spec: dict[str, Any]) -> list[dict[str, Any]]:
    ops: list[dict[str, Any]] = []
    http_methods = {"get", "post", "put", "patch", "delete"}
    for path_str, path_item in sorted(spec.get("paths", {}).items()):
        if not isinstance(path_item, dict):
            continue
        for method, op in sorted(path_item.items()):
            if method.lower() not in http_methods or not isinstance(op, dict):
                continue
            op_id = op.get("operationId") or f"{method}_{path_str}"
            path_params = re.findall(r"\{([^}]+)\}", path_str)
            has_body = isinstance(op.get("requestBody"), dict)
            ops.append(
                {
                    "operation_id": str(op_id),
                    "method": method.upper(),
                    "path": path_str,
                    "path_params": path_params,
                    "has_body": has_body,
                }
            )
    return ops


def _generate_angular_sdk(spec: dict[str, Any], out_dir: Path) -> list[str]:
    schemas: dict[str, Any] = spec.get("components", {}).get("schemas", {})
    model_lines = ["// Generated from OpenAPI 3.1 by BackendPlatform CLI.", ""]
    for raw_name, schema in sorted(schemas.items()):
        name = _to_pascal(raw_name)
        if not isinstance(schema, dict):
            continue
        props = schema.get("properties")
        if isinstance(props, dict):
            req = set(schema.get("required") or ())
            model_lines.append(f"export interface {name} {{")
            for prop_name, prop_schema in sorted(props.items()):
                opt = "" if prop_name in req else "?"
                ts_prop = json.dumps(prop_name) if not prop_name.isidentifier() else prop_name
                t = _ts_type(prop_schema) if isinstance(prop_schema, dict) else "unknown"
                model_lines.append(f"  {ts_prop}{opt}: {t};")
            model_lines.extend(["}", ""])
        else:
            model_lines.extend([f"export type {name} = {_ts_type(schema)};", ""])

    svc_lines = [
        "// Generated Angular HttpClient service stub from OpenAPI 3.1.",
        "import { HttpClient } from '@angular/common/http';",
        "import { Injectable, InjectionToken, inject } from '@angular/core';",
        "import { Observable } from 'rxjs';",
        "",
        "export const PLATFORM_API_BASE_URL = new InjectionToken<string>('PLATFORM_API_BASE_URL');",
        "",
        "@Injectable({ providedIn: 'root' })",
        "export class PlatformApiClient {",
        "  private readonly http = inject(HttpClient);",
        "  private readonly baseUrl = inject(PLATFORM_API_BASE_URL);",
        "",
    ]
    for op in _iter_operations(spec):
        method_name = _escape_ident(_to_camel(op["operation_id"]), _TS_RESERVED)
        params = [f"{_escape_ident(_to_camel(p), _TS_RESERVED)}: string" for p in op["path_params"]]
        if op["has_body"]:
            params.append("body: Record<string, unknown>")
        ts_path = op["path"]
        for p in op["path_params"]:
            arg_name = _escape_ident(_to_camel(p), _TS_RESERVED)
            ts_path = ts_path.replace(f"{{{p}}}", f"${{encodeURIComponent({arg_name})}}")
        http_fn = op["method"].lower()
        call_args = (
            f"`${{this.baseUrl}}{ts_path}`, body"
            if op["has_body"] and http_fn in {"post", "put", "patch"}
            else f"`${{this.baseUrl}}{ts_path}`"
        )
        svc_lines.append(
            f"  {method_name}({', '.join(params)}): Observable<unknown> {{"
        )
        svc_lines.append(f"    return this.http.{http_fn}<unknown>({call_args});")
        svc_lines.extend(["  }", ""])
    svc_lines.append("}")

    _write_text_atomic(out_dir / "models.ts", "\n".join(model_lines) + "\n")
    _write_text_atomic(out_dir / "api-client.service.ts", "\n".join(svc_lines) + "\n")
    _write_text_atomic(
        out_dir / "README.md",
        "# Angular SDK (Generated)\n\nGenerated from OpenAPI 3.1.\n",
    )
    return ["models.ts", "api-client.service.ts", "README.md"]


def _generate_flutter_sdk(spec: dict[str, Any], out_dir: Path) -> list[str]:
    schemas: dict[str, Any] = spec.get("components", {}).get("schemas", {})
    model_lines = ["// Generated from OpenAPI 3.1 by BackendPlatform CLI.", ""]
    for raw_name, schema in sorted(schemas.items()):
        name = _to_pascal(raw_name)
        if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
            continue
        props: dict[str, Any] = schema["properties"]
        req = set(schema.get("required") or ())
        model_lines.append(f"class {name} {{")
        field_meta: list[tuple[str, str, str, bool]] = []
        for prop_name, prop_schema in sorted(props.items()):
            dart_field = _escape_ident(_to_camel(prop_name), _DART_RESERVED)
            raw_t = _dart_type(prop_schema) if isinstance(prop_schema, dict) else "dynamic"
            is_req = prop_name in req
            if not is_req and raw_t != "dynamic" and not raw_t.endswith("?"):
                raw_t = f"{raw_t}?"
            field_meta.append((prop_name, dart_field, raw_t, is_req))
            model_lines.append(f"  final {raw_t} {dart_field};")
        ctor_args = ", ".join(
            f"{'required ' if is_req else ''}this.{field}" for _, field, _, is_req in field_meta
        )
        model_lines.append(f"  const {name}({{{ctor_args}}});")
        model_lines.append(f"  factory {name}.fromJson(Map<String, dynamic> json) => {name}(")
        for prop_name, dart_field, raw_t, _ in field_meta:
            cast = "json['" + prop_name + "']"
            model_lines.append(f"        {dart_field}: {cast} as {raw_t},")
        model_lines.append("      );")
        model_lines.append("  Map<String, dynamic> toJson() => {")
        for prop_name, dart_field, _, _ in field_meta:
            model_lines.append(f"        '{prop_name}': {dart_field},")
        model_lines.extend(["      };", "}", ""])

    client_lines = [
        "// Generated Dart/Flutter API client stub from OpenAPI 3.1.",
        "typedef ApiRequester = Future<dynamic> Function(",
        "  String method, String path, {Map<String, dynamic>? body});",
        "",
        "class PlatformApiClient {",
        "  final ApiRequester request;",
        "  const PlatformApiClient(this.request);",
        "",
    ]
    for op in _iter_operations(spec):
        method_name = _escape_ident(_to_camel(op["operation_id"]), _DART_RESERVED)
        params = [
            f"required String {_escape_ident(_to_camel(p), _DART_RESERVED)}"
            for p in op["path_params"]
        ]
        if op["has_body"]:
            params.append("Map<String, dynamic>? body")
        sig = f"{{{', '.join(params)}}}" if params else ""
        dart_path = op["path"]
        for p in op["path_params"]:
            arg_name = _escape_ident(_to_camel(p), _DART_RESERVED)
            dart_path = dart_path.replace(f"{{{p}}}", f"${{Uri.encodeComponent({arg_name})}}")
        body_arg = ", body: body" if op["has_body"] else ""
        client_lines.append(f"  Future<dynamic> {method_name}({sig}) =>")
        client_lines.append(f"      request('{op['method']}', '{dart_path}'{body_arg});")
    client_lines.extend(["}", ""])

    _write_text_atomic(out_dir / "models.dart", "\n".join(model_lines) + "\n")
    _write_text_atomic(out_dir / "api_client.dart", "\n".join(client_lines) + "\n")
    _write_text_atomic(
        out_dir / "README.md",
        "# Flutter/Dart SDK (Generated)\n\nGenerated from OpenAPI 3.1.\n",
    )
    return ["models.dart", "api_client.dart", "README.md"]


def _generate_python_sdk(spec: dict[str, Any], out_dir: Path) -> list[str]:
    schemas: dict[str, Any] = spec.get("components", {}).get("schemas", {})
    model_lines = [
        '"""Generated typed models from OpenAPI 3.1."""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any, Literal, TypedDict",
        "",
    ]
    for raw_name, schema in sorted(schemas.items()):
        name = _to_pascal(raw_name)
        if not isinstance(schema, dict):
            continue
        props = schema.get("properties")
        if isinstance(props, dict) and props:
            req = set(schema.get("required") or ())
            all_required = all(k in req for k in props)
            model_lines.append(f"class {name}(TypedDict, total={all_required}):")
            for prop_name, prop_schema in sorted(props.items()):
                py_field = _escape_ident(_to_snake(prop_name), _PY_RESERVED)
                py_t = _py_type(prop_schema) if isinstance(prop_schema, dict) else "Any"
                model_lines.append(f"    {py_field}: {py_t}")
            model_lines.append("")
        else:
            model_lines.extend([f"{name} = {_py_type(schema)}", ""])

    client_lines = [
        '"""Generated async httpx client stub from OpenAPI 3.1."""',
        "",
        "from __future__ import annotations",
        "",
        "from typing import Any",
        "from urllib.parse import quote",
        "",
        "import httpx",
        "",
        "",
        "class PlatformApiClient:",
        '    """Typed async client wrapper generated from OpenAPI 3.1."""',
        "",
        "    def __init__(self, http_client: httpx.AsyncClient) -> None:",
        "        self._http = http_client",
        "",
    ]
    for op in _iter_operations(spec):
        method_name = _escape_ident(_to_snake(op["operation_id"]), _PY_RESERVED)
        params = ["self"]
        for p in op["path_params"]:
            params.append(f"{_escape_ident(_to_snake(p), _PY_RESERVED)}: str")
        if op["has_body"]:
            params.append("body: dict[str, Any] | None = None")
        py_path = op["path"]
        for p in op["path_params"]:
            arg_name = _escape_ident(_to_snake(p), _PY_RESERVED)
            py_path = py_path.replace(f"{{{p}}}", f"{{quote({arg_name}, safe='')}}")
        kwargs = ", json=body" if op["has_body"] else ""
        client_lines.append(f"    async def {method_name}({', '.join(params)}) -> httpx.Response:")
        client_lines.append(
            f'        return await self._http.request("{op["method"]}", f"{py_path}"{kwargs})'
        )
        client_lines.append("")

    _write_text_atomic(out_dir / "__init__.py", '"""Generated Platform SDK."""\n')
    _write_text_atomic(out_dir / "models.py", "\n".join(model_lines) + "\n")
    _write_text_atomic(out_dir / "client.py", "\n".join(client_lines) + "\n")
    _write_text_atomic(
        out_dir / "README.md",
        "# Python SDK (Generated)\n\nGenerated from OpenAPI 3.1.\n",
    )
    return ["__init__.py", "models.py", "client.py", "README.md"]


def _handle_generate_sdk(args: argparse.Namespace) -> int:
    openapi_path = Path(args.openapi).resolve()
    if not openapi_path.is_file():
        raise CliError(f"OpenAPI file not found: {openapi_path}", exit_code=2)
    try:
        spec = json.loads(openapi_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError(f"Invalid OpenAPI JSON: {exc}", exit_code=2) from exc
    if not isinstance(spec, dict) or "paths" not in spec:
        raise CliError("OpenAPI document must be a JSON object with 'paths'.", exit_code=2)

    target = args.target
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if target == "angular":
        files = _generate_angular_sdk(spec, out_dir)
    elif target == "flutter":
        files = _generate_flutter_sdk(spec, out_dir)
    elif target == "python":
        files = _generate_python_sdk(spec, out_dir)
    else:
        raise CliError(f"Unsupported SDK target '{target}'.", exit_code=2)

    _emit_json(
        {
            "ok": True,
            "target": target,
            "openapi": str(openapi_path),
            "out_dir": str(out_dir),
            "operations": len(_iter_operations(spec)),
            "files_written": files,
        }
    )
    return 0


def _add_sdk_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--target", choices=("angular", "flutter", "python"), required=True)
    parser.add_argument("--openapi", required=True)
    parser.add_argument("--out", required=True)
    parser.set_defaults(handler=_handle_generate_sdk)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cli.py",
        description="Backend Core Platform CLI (STAGE 20 + V5 doctor/SDK/admin MFA).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-app", help="Generate an empty business-agnostic app scaffold.")
    p.add_argument("app_id")
    p.add_argument("--out", required=True)
    p.add_argument("--modules", default="core")
    p.set_defaults(handler=_handle_create_app)

    p = sub.add_parser("list-apps", help="List generated apps under a root directory.")
    p.add_argument("--root", required=True)
    p.set_defaults(handler=_handle_list_apps)

    p = sub.add_parser("list-modules", help="List registered platform modules and dependencies.")
    p.add_argument("--format", choices=("json", "table"), default="json")
    p.set_defaults(handler=_handle_list_modules)

    p = sub.add_parser("enable-module", help="Enable a registered module in app.json.")
    p.add_argument("app_dir")
    p.add_argument("module_id")
    p.set_defaults(handler=_handle_enable_module)

    p = sub.add_parser("disable-module", help="Non-destructively disable a module in app.json.")
    p.add_argument("app_dir")
    p.add_argument("module_id")
    p.set_defaults(handler=_handle_disable_module)

    p = sub.add_parser("validate-config", help="Validate env config without printing secrets.")
    p.add_argument("--env-file", required=True)
    p.add_argument("--env", choices=("local", "development", "test", "staging", "production"))
    p.set_defaults(handler=_handle_validate_config)

    p = sub.add_parser("generate-secrets", help="Generate CSPRNG secrets and RS256 keypair files.")
    p.add_argument("--out", required=True)
    p.add_argument("--key-size", type=int, default=2048)
    p.add_argument("--force", action="store_true")
    p.set_defaults(handler=_handle_generate_secrets)

    p = sub.add_parser("migrate", help="Run Alembic migrations against --db-url.")
    p.add_argument("--db-url", required=True)
    p.add_argument("--target", default="head")
    p.add_argument("--alembic-ini", default=str(ALEMBIC_DEFAULT_INI))
    p.set_defaults(handler=_handle_migrate)

    p = sub.add_parser("health-check", help="Verify /health/live and /health/ready probes.")
    p.add_argument("--url")
    p.add_argument("--in-process", action="store_true")
    p.add_argument("--timeout", type=float, default=5.0)
    p.set_defaults(handler=_handle_health_check)

    p = sub.add_parser("backup", help="Generate/validate non-destructive pgBackRest backup plan.")
    p.add_argument("--out", required=True)
    p.add_argument(
        "--type",
        dest="backup_type",
        choices=("full", "diff", "incr", "verify"),
        default="diff",
    )
    p.add_argument("--stanza", default="platform")
    dry_group = p.add_mutually_exclusive_group()
    dry_group.add_argument("--dry-run", action="store_true", default=True)
    dry_group.add_argument("--no-dry-run", action="store_true")
    p.set_defaults(handler=_handle_backup)

    p = sub.add_parser("restore-check", help="Validate backup manifest/checksums safely.")
    p.add_argument("--backup-dir", required=True)
    p.add_argument("--target")
    rc_group = p.add_mutually_exclusive_group()
    rc_group.add_argument("--dry-run", action="store_true", default=True)
    rc_group.add_argument("--no-dry-run", action="store_true")
    p.set_defaults(handler=_handle_restore_check)

    p = sub.add_parser("generate-openapi", help="Export live FastAPI OpenAPI 3.1 JSON.")
    p.add_argument("--out", required=True)
    p.add_argument("--profile", choices=("v4", "full"), default="full")
    p.set_defaults(handler=_handle_generate_openapi)

    # SC-19: generate-client is a thin alias delegating directly to generate-sdk.
    p = sub.add_parser("generate-sdk", help="Generate typed Angular/Flutter/Python SDK stubs.")
    _add_sdk_arguments(p)

    p = sub.add_parser("generate-client", help="Alias for generate-sdk (SC-19).")
    _add_sdk_arguments(p)

    p = sub.add_parser("doctor", help="Diagnose Python, packages, config, Nginx CORS & compose.")
    p.add_argument("--env-file")
    p.add_argument("--nginx-dir")
    p.add_argument("--compose-file")
    p.add_argument("--ports")
    p.add_argument("--json", action="store_true")
    p.set_defaults(handler=_handle_doctor)

    p = sub.add_parser("enroll-admin-mfa", help="Out-of-band CLI admin TOTP enrollment (D-08).")
    p.add_argument("--user-id", required=True)
    p.add_argument("--issuer", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--force", action="store_true")
    p.set_defaults(handler=_handle_enroll_admin_mfa)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.handler(args))
    except CliError as exc:
        print(json.dumps({"ok": False, "code": exc.code, "error": str(exc)}), file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
