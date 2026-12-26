"""Unit validation tests for T-1.4 production infrastructure templates."""

from __future__ import annotations

import configparser
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_DIR = REPO_ROOT / "platform"
INFRA_DIR = PLATFORM_DIR / "infrastructure"

COMPOSE_PROD = PLATFORM_DIR / "compose.yaml"
COMPOSE_DEV = PLATFORM_DIR / "compose.dev.yaml"
COMPOSE_TEST = PLATFORM_DIR / "compose.test.yaml"
ENV_EXAMPLE = REPO_ROOT / ".env.example"

NGINX_FILES = (
    INFRA_DIR / "nginx" / "nginx.conf",
    INFRA_DIR / "nginx" / "client.conf.template",
    INFRA_DIR / "nginx" / "admin.conf.template",
)

DOCKERFILES = (
    INFRA_DIR / "docker" / "Dockerfile.api",
    INFRA_DIR / "docker" / "Dockerfile.worker",
    INFRA_DIR / "postgres" / "Dockerfile",
)

YAML_FILES = (
    COMPOSE_PROD,
    COMPOSE_DEV,
    COMPOSE_TEST,
    INFRA_DIR / "monitoring" / "prometheus.yml",
    INFRA_DIR / "monitoring" / "alerts.yml",
    INFRA_DIR / "monitoring" / "otel-collector.yaml",
)

JSON_FILES = (
    INFRA_DIR / "monitoring" / "grafana" / "dashboards" / "core-overview.json",
)

LF_REQUIRED_FILES = (
    COMPOSE_PROD,
    COMPOSE_DEV,
    COMPOSE_TEST,
    ENV_EXAMPLE,
    *NGINX_FILES,
    *DOCKERFILES,
    INFRA_DIR / "postgres" / "init-roles.sql.template",
    INFRA_DIR / "postgres" / "pgbouncer.ini",
    INFRA_DIR / "postgres" / "userlist.txt.example",
    INFRA_DIR / "redis" / "redis-cache.conf",
    INFRA_DIR / "redis" / "redis-control.conf",
    INFRA_DIR / "redis" / "users.acl.template",
    INFRA_DIR / "monitoring" / "prometheus.yml",
    INFRA_DIR / "monitoring" / "alerts.yml",
    INFRA_DIR / "monitoring" / "otel-collector.yaml",
    INFRA_DIR / "backup" / "pgbackrest.conf.template",
    INFRA_DIR / "backup" / "backup.sh",
    INFRA_DIR / "backup" / "restore-check.sh",
)

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"glpat-[A-Za-z0-9_-]{10,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)SCRAM-SHA-256\$\d+:[A-Za-z0-9+/=]{12,}"),
)

DATA_SERVICES = ("postgres", "pgbouncer", "redis-cache", "redis-control")
FULL_PROFILE_SERVICES = (
    "prometheus",
    "grafana",
    "alertmanager",
    "otel-collector",
    "pgbackrest",
)


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path} must parse as a YAML mapping."
    return data


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", LF_REQUIRED_FILES, ids=lambda p: p.name)
def test_lf_line_endings(path: Path) -> None:
    raw = path.read_bytes()
    assert b"\r\n" not in raw, f"{path} contains CRLF line endings; must use LF."
    assert b"\r" not in raw, f"{path} contains bare CR bytes; must use LF."


@pytest.mark.parametrize("path", YAML_FILES, ids=lambda p: p.name)
def test_yaml_files_parse_cleanly(path: Path) -> None:
    parsed = _load_yaml(path)
    assert parsed, f"{path} parsed to an empty mapping."


@pytest.mark.parametrize("path", JSON_FILES, ids=lambda p: p.name)
def test_json_files_parse_cleanly(path: Path) -> None:
    parsed = json.loads(_read_text(path))
    assert isinstance(parsed, dict)
    assert len(parsed.get("panels", [])) >= 6


def test_zero_real_secrets_in_all_templates() -> None:
    targets = (*LF_REQUIRED_FILES, *JSON_FILES)
    for path in targets:
        text = _read_text(path)
        for pattern in SECRET_PATTERNS:
            assert pattern.search(text) is None, f"Potential secret in {path}: {pattern.pattern}"


def test_env_example_has_required_placeholders_and_no_inline_secrets() -> None:
    content = _read_text(ENV_EXAMPLE)
    env_map: dict[str, str] = {}
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, sep, value = stripped.partition("=")
        assert sep == "=", f"Malformed .env.example line: {line}"
        env_map[key.strip()] = value.strip()

    required_keys = (
        "APP_URL",
        "WEB_ORIGINS",
        "ADMIN_ORIGINS",
        "WS_ALLOWED_ORIGINS",
        "STORAGE_CORS",
        "DB_URL_FILE",
        "PGBOUNCER_HOST",
        "REDIS_CACHE_URL_FILE",
        "REDIS_CONTROL_URL_FILE",
        "JWT_PRIVATE_KEY_FILE",
        "JWT_PUBLIC_KEY_FILE",
        "SMS_API_KEY_FILE",
        "SMTP_PASSWORD_FILE",
        "ZARINPAL_MERCHANT_ID_FILE",
        "ZIBAL_MERCHANT_ID_FILE",
        "NEXTPAY_API_KEY_FILE",
        "SYNC_AV_MAX_BYTES",
        "SYNC_AV_TIMEOUT_SEC",
        "AI_ENABLED",
        "MCP_ENABLED",
        "BRIDGE_ENABLED",
        "PUSH_ADAPTER_ENABLED",
        "BACKUP_ARCHIVE_TIMEOUT_SEC",
    )
    for key in required_keys:
        assert key in env_map, f"Missing required key in .env.example: {key}"

    assert env_map["SYNC_AV_MAX_BYTES"] == "26214400"
    assert env_map["SYNC_AV_TIMEOUT_SEC"] == "15"
    assert env_map["AI_ENABLED"] == "false"
    assert env_map["MCP_ENABLED"] == "false"
    assert env_map["BRIDGE_ENABLED"] == "false"
    assert env_map["PUSH_ADAPTER_ENABLED"] == "false"
    # Deprecated legacy keys must not be active (D-10)
    assert "REDIS_URL" not in env_map
    assert "REDIS_URL_FILE" not in env_map
    assert "CORS_ORIGINS" not in env_map
    # Ensure secret-like keys never contain literal values
    for key, value in env_map.items():
        if key.endswith(("_PASSWORD", "_SECRET", "_API_KEY", "_PRIVATE_KEY")):
            assert value == "", f"Literal secret key {key} must not have a value in .env.example."


def test_compose_prod_invariants() -> None:
    text = _read_text(COMPOSE_PROD)
    assert "--env-file ../.env" in text

    data = _load_yaml(COMPOSE_PROD)
    services: dict[str, Any] = data["services"]
    networks: dict[str, Any] = data["networks"]

    assert networks["data"]["internal"] is True
    assert networks["proxy"]["internal"] is True
    assert networks["monitoring"]["internal"] is True

    expected_default = ("api", "worker", *DATA_SERVICES, "nginx")
    for svc_name in (*expected_default, *FULL_PROFILE_SERVICES):
        assert svc_name in services, f"Missing service '{svc_name}' in compose.yaml"
        svc = services[svc_name]
        assert "cpus" in svc, f"{svc_name} missing cpus limit"
        assert "mem_limit" in svc, f"{svc_name} missing mem_limit"
        assert "healthcheck" in svc, f"{svc_name} missing healthcheck"
        user = str(svc.get("user", ""))
        assert user and not user.startswith(("0:", "root")), f"{svc_name} must run non-root"

    for svc_name in expected_default:
        assert "profiles" not in services[svc_name], f"{svc_name} must run in default profile"

    for svc_name in FULL_PROFILE_SERVICES:
        assert "full" in services[svc_name].get("profiles", []), (
            f"{svc_name} must belong to profiles: ['full']"
        )

    for svc_name in DATA_SERVICES:
        svc = services[svc_name]
        assert not svc.get("ports"), f"{svc_name} must NOT publish host ports"
        svc_nets = set(svc.get("networks", []))
        assert "edge" not in svc_nets, f"{svc_name} must NOT attach to edge network"
        assert "egress" not in svc_nets, f"{svc_name} must NOT attach to egress network"


def test_compose_test_ephemeral_isolated() -> None:
    data = _load_yaml(COMPOSE_TEST)
    services: dict[str, Any] = data["services"]
    assert data["networks"]["test_net"]["internal"] is True

    for svc_name, svc in services.items():
        assert not svc.get("ports"), f"compose.test.yaml {svc_name} must not publish ports"
        assert svc.get("tmpfs"), f"compose.test.yaml {svc_name} should use tmpfs"
        assert svc.get("user") and not str(svc["user"]).startswith(("0:", "root"))


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_dockerfiles_use_non_root_user(path: Path) -> None:
    text = _read_text(path)
    user_lines = [line.strip() for line in text.splitlines() if line.strip().startswith("USER ")]
    assert user_lines, f"{path} must declare a non-root USER."
    final_user = user_lines[-1].removeprefix("USER ").strip()
    assert final_user not in {"root", "0", "0:0"}, f"{path} final USER cannot be root."


def test_nginx_adr03_zero_cors_and_routing_rules() -> None:
    for path in NGINX_FILES:
        text = _read_text(path)
        assert "access-control-allow-" not in text.lower(), (
            f"ADR-03 violation: {path} must not emit Access-Control-Allow-* headers."
        )

    client_conf = _read_text(INFRA_DIR / "nginx" / "client.conf.template")
    assert "location ^~ /api/v1/internal/" in client_conf
    assert "return 404;" in client_conf
    assert "client_max_body_size ${UPLOAD_MAX_BODY_SIZE};" in client_conf
    assert "location ^~ /_internal/storage/" in client_conf
    assert "internal;" in client_conf
    assert "proxy_set_header Upgrade $http_upgrade;" in client_conf
    assert "proxy_set_header Connection $connection_upgrade;" in client_conf
    assert "proxy_read_timeout 90s;" in client_conf

    admin_conf = _read_text(INFRA_DIR / "nginx" / "admin.conf.template")
    assert "location ^~ /api/v1/admin/" in admin_conf
    assert "location ^~ /api/v1/internal/" in admin_conf
    assert "location = /metrics" in admin_conf
    assert "proxy_read_timeout 90s;" in admin_conf
    assert "allow ${HEALTH_ALLOW_CIDR};" in admin_conf


def test_postgres_roles_and_pgbouncer_transaction_mode() -> None:
    sql = _read_text(INFRA_DIR / "postgres" / "init-roles.sql.template")
    assert "CREATE ROLE __APP_OWNER_ROLE__" in sql
    assert "CREATE ROLE __APP_MIGRATOR_ROLE__" in sql
    assert "CREATE ROLE __APP_RUNTIME_ROLE__" in sql
    assert "REVOKE CONNECT ON DATABASE __APP_DB__ FROM PUBLIC;" in sql
    assert "CREATE EXTENSION IF NOT EXISTS vector;" in sql
    assert "GRANT USAGE, CREATE ON SCHEMA public TO __APP_RUNTIME_ROLE__" not in sql
    assert "GRANT ALL" not in sql.split("Migrator:")[-1]

    parser = configparser.ConfigParser(inline_comment_prefixes=(";",))
    parser.read(INFRA_DIR / "postgres" / "pgbouncer.ini", encoding="utf-8")
    assert parser.get("pgbouncer", "pool_mode") == "transaction"
    assert parser.get("pgbouncer", "auth_type") == "scram-sha-256"

    userlist = _read_text(INFRA_DIR / "postgres" / "userlist.txt.example")
    assert "<REPLACE_WITH_SCRAM_SHA_256_VERIFIER>" in userlist


def test_redis_dual_instance_policies_and_acl() -> None:
    cache_conf = _read_text(INFRA_DIR / "redis" / "redis-cache.conf")
    assert "maxmemory-policy allkeys-lru" in cache_conf
    assert "appendonly no" in cache_conf
    assert 'rename-command FLUSHALL ""' in cache_conf
    assert 'rename-command KEYS ""' in cache_conf
    assert 'rename-command CONFIG ""' in cache_conf

    control_conf = _read_text(INFRA_DIR / "redis" / "redis-control.conf")
    assert "maxmemory-policy noeviction" in control_conf
    assert "appendonly yes" in control_conf
    assert 'rename-command FLUSHALL ""' in control_conf
    assert 'rename-command KEYS ""' in control_conf
    assert 'rename-command CONFIG ""' in control_conf

    acl = _read_text(INFRA_DIR / "redis" / "users.acl.template")
    assert "user default off" in acl
    assert "-flushall" in acl
    assert "-keys" in acl
    assert "-config" in acl
    assert "~__ENV__:__APP_ID__:v4:" in acl


def test_monitoring_alerts_exact_thresholds() -> None:
    data = _load_yaml(INFRA_DIR / "monitoring" / "alerts.yml")
    alerts: dict[str, dict[str, Any]] = {}
    for group in data["groups"]:
        for rule in group["rules"]:
            alerts[rule["alert"]] = rule

    assert "> 0.05" in alerts["PlatformHttp5xxHigh"]["expr"]
    assert alerts["PlatformHttp5xxHigh"]["for"] == "5m"
    assert ">= 100" in alerts["PlatformHttp5xxHigh"]["expr"]

    assert "> 0.80" in alerts["PlatformDbPoolHighUtilization"]["expr"]
    assert "< 0.20" in alerts["PlatformDiskFreeLow"]["expr"]

    assert "> 120" in alerts["PlatformWalArchiveLagWarning"]["expr"]
    assert alerts["PlatformWalArchiveLagWarning"]["for"] == "2m"
    assert "> 300" in alerts["PlatformWalArchiveLagCritical"]["expr"]
    assert alerts["PlatformWalArchiveLagCritical"]["for"] == "5m"

    assert "> 93600" in alerts["PlatformBackupTooOld"]["expr"]
    assert "> 60" in alerts["PlatformOutboxOldestEventHigh"]["expr"]

    assert "PlatformNextPayVerifyDeadlineNear" in alerts
    assert "PlatformOtpSpike" in alerts
    assert "PlatformRefreshTokenReuseSpike" in alerts


def test_pgbackrest_encryption_retention_and_restore_safety() -> None:
    conf = _read_text(INFRA_DIR / "backup" / "pgbackrest.conf.template")
    assert "archive_timeout = 60s" in conf
    assert "repo1-cipher-type=aes-256-cbc" in conf
    assert "repo2-cipher-type=aes-256-cbc" in conf
    assert "repo1-retention-diff=30" in conf
    assert "repo1-retention-full=8" in conf
    assert "repo2-retention-full=12" in conf

    backup_sh = _read_text(INFRA_DIR / "backup" / "backup.sh")
    assert "set -euo pipefail" in backup_sh
    assert "flock -n" in backup_sh

    restore_sh = _read_text(INFRA_DIR / "backup" / "restore-check.sh")
    assert "set -euo pipefail" in restore_sh
    assert "RESTORE_ISOLATED_NETWORK" in restore_sh
    assert "/var/lib/postgresql/data" in restore_sh
    assert 'export MOCK_MODE="true"' in restore_sh
