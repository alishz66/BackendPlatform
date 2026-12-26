"""Contract parity tests for dual OpenAPI exports, live app, MCP.json, and Postman v2.1."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

from pydantic import SecretStr

from configuration.settings import Settings
from core.main import create_app
from registry.bootstrap import FULL_PLATFORM_MODULE_IDS, build_full_platform_registry

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_OPENAPI_PATH = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"
STRICT_OPENAPI_PATH = REPO_ROOT / "platform" / "docs" / "openapi_v4_strict.json"
V41_OPENAPI_PATH = REPO_ROOT / "platform" / "docs" / "openapi_v41_additive.json"
BASELINE_MCP_PATH = REPO_ROOT / "docs" / "contracts" / "MCP.json"
MCP_CATALOG_PATH = REPO_ROOT / "platform" / "src" / "mcp" / "catalog.py"
POSTMAN_PATH = REPO_ROOT / "platform" / "docs" / "postman_collection.json"
CONTRACT_DIFF_PATH = REPO_ROOT / "platform" / "docs" / "contract_diff.py"

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\."),  # JWT
    re.compile(r"sk-[A-Za-z0-9]{20,}"),  # AI API key
    re.compile(r"AKIA[0-9A-Z]{16}"),  # AWS access key
    re.compile(r"glpat-[A-Za-z0-9_-]{15,}"),  # GitLab PAT
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),  # PEM key
)


def _load_contract_diff() -> ModuleType:
    spec = importlib.util.spec_from_file_location("contract_diff", CONTRACT_DIFF_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _build_full_live_openapi() -> dict[str, Any]:
    realtime_stub = SimpleNamespace(
        hub=SimpleNamespace(start_listeners=lambda: None, stop_listeners=lambda: None)
    )
    mcp_stub = SimpleNamespace(settings=SimpleNamespace(mcp_enabled=True))
    registry = build_full_platform_registry(
        enabled_modules=FULL_PLATFORM_MODULE_IDS,
        identity_service=SimpleNamespace(),
        admin_service=SimpleNamespace(),
        monitoring_service=SimpleNamespace(),
        notification_service=SimpleNamespace(),
        storage_service_v4=SimpleNamespace(),
        storage_service_v41a=SimpleNamespace(),
        storage_service_v41b=SimpleNamespace(),
        realtime_service=realtime_stub,
        billing_service=SimpleNamespace(),
        bridge_service=SimpleNamespace(),
        mcp_service=mcp_stub,
        ai_service=SimpleNamespace(),
        knowledge_service=SimpleNamespace(),
    )
    settings = Settings(
        app_id="contract-parity",
        environment="test",
        enabled_modules=FULL_PLATFORM_MODULE_IDS,
        docs_enabled=True,
        allowed_hosts=("testserver", "localhost", "127.0.0.1"),
        jwt_private_key=SecretStr("test-only-jwt-priv"),
        jwt_public_key=SecretStr("test-only-jwt-pub"),
        session_secret=SecretStr("test-only-session"),
        payment_merchant_secret=SecretStr("test-only-payment"),
        sms_api_key=SecretStr("test-only-sms"),
        smtp_password=SecretStr("test-only-smtp"),
        extra_secrets={"storage_signing_secret": SecretStr("test-only-storage")},
    )
    app = create_app(settings=settings, registry=registry)
    return app.openapi()


def test_strict_openapi_export_matches_baseline() -> None:
    diff_mod = _load_contract_diff()
    baseline = json.loads(BASELINE_OPENAPI_PATH.read_text(encoding="utf-8"))
    strict = json.loads(STRICT_OPENAPI_PATH.read_text(encoding="utf-8"))

    report = diff_mod.diff_strict_openapi(strict, baseline)
    assert report.ok, f"Strict OpenAPI drift: {report.errors}"
    assert report.summary["paths"] == 82
    assert report.summary["operations"] == 85
    assert report.summary["schemas"] == 43
    assert report.summary["additional_properties_false"] == 42
    assert report.summary["security_schemes"] == 5
    assert report.summary["idempotency_key_ops"] == 25
    assert report.summary["if_match_ops"] == 1
    assert report.summary["x_permission_eq_opid"] == 39

    ops = diff_mod.extract_operations(strict)
    assert {
        "panel_get_auth_csrf",
        "panel_post_auth_refresh",
        "panel_post_auth_logout",
    }.issubset(ops)
    assert (
        sum(
            1
            for o in ops.values()
            if o.x_access == "admin" and o.x_permission == o.operation_id
        )
        == 35
    )
    assert ops["stream_ticket"].status_codes == ("201",)
    assert ops["admin_stream_ticket"].status_codes == ("201",)
    assert ops["post_admin_roles"].status_codes == ("201",)
    assert ops["post_auth_otp_request"].status_codes == ("202",)
    assert ops["post_ai_runs"].status_codes == ("202",)
    assert ops["post_admin_ai_runs"].status_codes == ("202",)
    assert ops["post_auth_native_logout"].status_codes == ("204",)
    assert ops["get_payments_callback_provider"].status_codes == ("303",)


def test_live_fastapi_app_matches_all_85_v4_operations_and_schemas() -> None:
    diff_mod = _load_contract_diff()
    baseline = json.loads(BASELINE_OPENAPI_PATH.read_text(encoding="utf-8"))
    live = _build_full_live_openapi()

    report = diff_mod.diff_live_openapi(live, baseline, api_prefix="/api/v1")
    assert report.ok, f"Live OpenAPI drift: {report.errors}"
    assert report.summary["matched_v4_operations"] == 85
    assert report.summary["additive_operations"] == 34

    # Verify zero breaking drift on protected V4 schemas.
    b_schemas = baseline["components"]["schemas"]
    l_schemas = live["components"]["schemas"]
    for name in ("Upload", "File", "Ok", "Grant", "Answer"):
        assert sorted(l_schemas[name]["properties"]) == sorted(b_schemas[name]["properties"])
        assert l_schemas[name].get("additionalProperties") is False
    assert sorted(l_schemas["StreamTicket"]["properties"]) == sorted(
        b_schemas["StreamTicket"]["properties"]
    )
    assert l_schemas["StreamTicket"].get("additionalProperties") is not False


def test_v41_additive_export_integrity_and_hardening() -> None:
    baseline = json.loads(BASELINE_OPENAPI_PATH.read_text(encoding="utf-8"))
    v41 = json.loads(V41_OPENAPI_PATH.read_text(encoding="utf-8"))

    assert v41["openapi"] == "3.1.0"
    assert v41["info"]["version"] == "4.1.0"

    # Zero broken internal $ref pointers.
    schemas = v41["components"]["schemas"]
    broken: list[str] = []

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
                target = ref.split("/")[-1]
                if target not in schemas:
                    broken.append(ref)
            for value in node.values():
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(v41)
    assert not broken, f"Broken $ref pointers in v41 export: {broken}"

    # Realtime ops tagged (D-03).
    assert v41["paths"]["/realtime/tickets"]["post"]["tags"] == ["realtime"]
    assert v41["paths"]["/admin/realtime/tickets"]["post"]["tags"] == ["realtime"]

    # Additive V4.1 routes present.
    assert "202" in v41["paths"]["/files/{id}/confirm-async"]["post"]["responses"]
    assert "/files/local-upload/{token}" in v41["paths"]
    assert "get" in v41["paths"]["/knowledge/documents"]

    # Tightened bounds (D-04, D-14, Review Finding #1).
    upload_rb = v41["paths"]["/files/upload-url"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert upload_rb["properties"]["size"]["minimum"] == 1

    intent_rb = v41["paths"]["/internal/intents"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert intent_rb["properties"]["amount"]["minimum"] == 1
    assert schemas["Intent"]["properties"]["amount"]["minimum"] == 1

    jobs_params = {p["name"]: p for p in v41["paths"]["/admin/jobs"]["get"]["parameters"]}
    assert jobs_params["limit"]["schema"]["maximum"] == 100

    rag_rb = v41["paths"]["/knowledge/search"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert rag_rb["properties"]["limit"]["maximum"] == 5

    # HITL A4 manual_required refund status + D-13 note + cursor params.
    assert "manual_required" in schemas["Refund"]["properties"]["status"]["enum"]
    assert "x-v41-hardening-note" in v41["paths"]["/admin/roles/{id}"]["put"]
    for path in ("/admin/ai/proposals", "/admin/connections"):
        pnames = {p["name"] for p in v41["paths"][path]["get"]["parameters"]}
        assert {"cursor", "limit"}.issubset(pnames)

    # Protected V4 schemas remain unchanged with zero extra fields.
    b_schemas = baseline["components"]["schemas"]
    for name in ("Upload", "File", "Ok", "Grant", "Answer", "StreamTicket"):
        assert schemas[name] == b_schemas[name]


def test_mcp_catalog_parity_and_contract_diff_cli(tmp_path: Path) -> None:
    diff_mod = _load_contract_diff()
    baseline = json.loads(BASELINE_OPENAPI_PATH.read_text(encoding="utf-8"))

    mcp_report = diff_mod.diff_mcp_catalog(
        MCP_CATALOG_PATH,
        BASELINE_MCP_PATH,
        openapi_spec=baseline,
    )
    assert mcp_report.ok, f"MCP drift: {mcp_report.errors}"
    assert mcp_report.summary["baseline_tools"] == 10
    assert mcp_report.summary["catalog_tools"] == 10

    live_path = tmp_path / "live_openapi.json"
    live_path.write_text(json.dumps(_build_full_live_openapi()), encoding="utf-8")
    exit_code = diff_mod.run_cli(["--live-openapi", str(live_path), "--json"])
    assert exit_code == 0


def test_postman_collection_v21_valid_and_zero_secrets() -> None:
    raw = POSTMAN_PATH.read_text(encoding="utf-8")
    for pattern in _SECRET_PATTERNS:
        assert not pattern.search(raw), f"Potential hardcoded secret matched {pattern.pattern}"

    collection = json.loads(raw)
    assert collection["info"]["schema"] == (
        "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"
    )
    var_keys = {v["key"] for v in collection["variable"]}
    assert "base_url" in var_keys
    assert any("{{base_url}}" in raw for _ in (1,))

    folder_names = {f["name"] for f in collection["item"]}
    expected_folders = {
        "core",
        "storage",
        "storage_v41",
        "notifications",
        "realtime",
        "billing",
        "bridge",
        "ai",
        "knowledge",
        "ops",
        "mcp",
    }
    assert expected_folders.issubset(folder_names)
    total_requests = sum(len(f["item"]) for f in collection["item"])
    assert total_requests >= 130
