"""Zero-dependency OpenAPI 3.1 and MCP contract diff checker (SC-08, SC-22)."""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASELINE_OPENAPI = REPO_ROOT / "docs" / "Backend_Core_OpenAPI.json"
DEFAULT_STRICT_OPENAPI = REPO_ROOT / "platform" / "docs" / "openapi_v4_strict.json"
DEFAULT_V41_OPENAPI = REPO_ROOT / "platform" / "docs" / "openapi_v41_additive.json"
DEFAULT_BASELINE_MCP = REPO_ROOT / "docs" / "contracts" / "MCP.json"
DEFAULT_MCP_CATALOG_PY = REPO_ROOT / "platform" / "src" / "mcp" / "catalog.py"

HTTP_METHODS: frozenset[str] = frozenset(
    {"get", "post", "put", "patch", "delete", "head", "options"}
)
PROTECTED_V4_SCHEMAS: tuple[str, ...] = (
    "Upload",
    "File",
    "Ok",
    "Grant",
    "Answer",
    "StreamTicket",
)
STRICT_ADD_PROPS_FALSE_EXCEPTION: str = "StreamTicket"


@dataclass(frozen=True, slots=True)
class OperationInfo:
    """Normalized operation signature extracted from an OpenAPI document."""

    operation_id: str
    method: str
    path: str
    status_codes: tuple[str, ...]
    required_headers: tuple[str, ...]
    x_access: str | None
    x_permission: str | None
    x_module: str | None
    tags: tuple[str, ...]


@dataclass(slots=True)
class ContractDiffReport:
    """Structured result emitted by OpenAPI and MCP contract checks."""

    check_name: str
    errors: list[str] = field(default_factory=list)
    extra_operations: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "ok": self.ok,
            "summary": self.summary,
            "errors": self.errors,
            "extra_operations": self.extra_operations,
        }


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _normalize_path(path: str, strip_prefix: str) -> str:
    if strip_prefix and path.startswith(strip_prefix):
        trimmed = path[len(strip_prefix) :]
        return trimmed if trimmed.startswith("/") else f"/{trimmed}"
    return path


def extract_operations(
    spec: Mapping[str, Any],
    *,
    strip_prefix: str = "",
) -> dict[str, OperationInfo]:
    """Extract all operations keyed by operationId from an OpenAPI 3.1 mapping."""
    ops: dict[str, OperationInfo] = {}
    paths = spec.get("paths", {})
    if not isinstance(paths, Mapping):
        return ops
    for raw_path, path_item in paths.items():
        if not isinstance(raw_path, str) or not isinstance(path_item, Mapping):
            continue
        norm_path = _normalize_path(raw_path, strip_prefix)
        for method, operation in path_item.items():
            if not isinstance(method, str) or method.lower() not in HTTP_METHODS:
                continue
            if not isinstance(operation, Mapping):
                continue
            op_id = operation.get("operationId")
            if not isinstance(op_id, str) or not op_id:
                continue
            raw_responses = operation.get("responses", {})
            codes = (
                tuple(sorted(str(k) for k in raw_responses if str(k) != "default"))
                if isinstance(raw_responses, Mapping)
                else ()
            )
            req_headers: list[str] = []
            for param in operation.get("parameters", ()):
                if (
                    isinstance(param, Mapping)
                    and param.get("in") == "header"
                    and param.get("required") is True
                    and isinstance(param.get("name"), str)
                ):
                    req_headers.append(param["name"])
            raw_tags = operation.get("tags", ())
            tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, list) else ()
            x_acc = operation.get("x-access")
            x_perm = operation.get("x-permission")
            x_mod = operation.get("x-module")
            ops[op_id] = OperationInfo(
                operation_id=op_id,
                method=method.upper(),
                path=norm_path,
                status_codes=codes,
                required_headers=tuple(sorted(req_headers)),
                x_access=x_acc if isinstance(x_acc, str) else None,
                x_permission=x_perm if isinstance(x_perm, str) else None,
                x_module=x_mod if isinstance(x_mod, str) else None,
                tags=tags,
            )
    return ops


def _check_protected_schemas(
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
    errors: list[str],
    *,
    strict_exception_none: bool,
) -> None:
    b_schemas = baseline.get("components", {}).get("schemas", {})
    c_schemas = candidate.get("components", {}).get("schemas", {})
    for name in PROTECTED_V4_SCHEMAS:
        bs = b_schemas.get(name)
        cs = c_schemas.get(name)
        if not isinstance(bs, Mapping):
            errors.append(f"Baseline missing protected schema '{name}'.")
            continue
        if not isinstance(cs, Mapping):
            errors.append(f"Candidate missing protected V4 schema '{name}'.")
            continue
        b_props = sorted(bs.get("properties", {}).keys())
        c_props = sorted(cs.get("properties", {}).keys())
        if b_props != c_props:
            errors.append(
                f"Schema '{name}' properties drifted: baseline={b_props} vs candidate={c_props}."
            )
        b_req = sorted(bs.get("required", []))
        c_req = sorted(cs.get("required", []))
        if b_req != c_req:
            errors.append(
                f"Schema '{name}' required fields drifted: baseline={b_req} vs candidate={c_req}."
            )
        c_add = cs.get("additionalProperties")
        if name == STRICT_ADD_PROPS_FALSE_EXCEPTION:
            if strict_exception_none and c_add is not None:
                errors.append(
                    f"Schema '{name}' must keep additionalProperties unset (got {c_add!r})."
                )
            elif not strict_exception_none and c_add is False:
                errors.append(f"Schema '{name}' unexpectedly locked additionalProperties to false.")
        elif c_add is not False:
            errors.append(
                f"Schema '{name}' must enforce additionalProperties: false (got {c_add!r})."
            )


def diff_strict_openapi(
    candidate: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> ContractDiffReport:
    """Verify strict V4.0 OpenAPI parity against docs/Backend_Core_OpenAPI.json."""
    errors: list[str] = []
    b_paths = set(baseline.get("paths", {}).keys())
    c_paths = set(candidate.get("paths", {}).keys())
    if b_paths != c_paths:
        errors.append(
            f"Path mismatch: missing={sorted(b_paths - c_paths)}, "
            f"extra={sorted(c_paths - b_paths)}."
        )

    b_ops = extract_operations(baseline)
    c_ops = extract_operations(candidate)
    missing_ops = sorted(set(b_ops) - set(c_ops))
    extra_ops = sorted(set(c_ops) - set(b_ops))
    if missing_ops:
        errors.append(f"Missing operations: {missing_ops}")
    if extra_ops:
        errors.append(f"Unexpected extra operations in strict spec: {extra_ops}")

    idem_count = 0
    if_match_count = 0
    xperm_eq_count = 0
    for oid in sorted(set(b_ops) & set(c_ops)):
        bo, co = b_ops[oid], c_ops[oid]
        if (bo.method, bo.path) != (co.method, co.path):
            errors.append(
                f"Op '{oid}' route mismatch: ({bo.method} {bo.path}) vs ({co.method} {co.path})."
            )
        if bo.status_codes != co.status_codes:
            errors.append(f"Op '{oid}' status mismatch: {bo.status_codes} vs {co.status_codes}.")
        if bo.required_headers != co.required_headers:
            errors.append(
                f"Op '{oid}' headers mismatch: {bo.required_headers} vs {co.required_headers}."
            )
        if (bo.x_access, bo.x_permission, bo.x_module) != (
            co.x_access,
            co.x_permission,
            co.x_module,
        ):
            errors.append(f"Op '{oid}' x-* metadata mismatch.")
        if "Idempotency-Key" in co.required_headers:
            idem_count += 1
        if "If-Match" in co.required_headers:
            if_match_count += 1
        if co.x_permission is not None and co.x_permission == co.operation_id:
            xperm_eq_count += 1

    b_schemas = baseline.get("components", {}).get("schemas", {})
    c_schemas = candidate.get("components", {}).get("schemas", {})
    if set(b_schemas) != set(c_schemas):
        errors.append(
            f"Schema set mismatch: missing={sorted(set(b_schemas) - set(c_schemas))}, "
            f"extra={sorted(set(c_schemas) - set(b_schemas))}."
        )
    add_props_false = sum(
        1
        for v in c_schemas.values()
        if isinstance(v, Mapping) and v.get("additionalProperties") is False
    )
    if add_props_false != 42:
        errors.append(
            f"Expected 42 schemas with additionalProperties: false, got {add_props_false}."
        )

    b_sec = baseline.get("components", {}).get("securitySchemes", {})
    c_sec = candidate.get("components", {}).get("securitySchemes", {})
    if b_sec != c_sec:
        errors.append("components.securitySchemes mismatch against baseline.")

    _check_protected_schemas(candidate, baseline, errors, strict_exception_none=True)
    if candidate != baseline:
        errors.append("Strict OpenAPI export is not semantically identical to baseline JSON.")

    return ContractDiffReport(
        check_name="openapi_v4_strict",
        errors=errors,
        extra_operations=extra_ops,
        summary={
            "paths": len(c_paths),
            "operations": len(c_ops),
            "schemas": len(c_schemas),
            "additional_properties_false": add_props_false,
            "security_schemes": len(c_sec),
            "idempotency_key_ops": idem_count,
            "if_match_ops": if_match_count,
            "x_permission_eq_opid": xperm_eq_count,
        },
    )


def diff_live_openapi(
    live: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    api_prefix: str = "/api/v1",
) -> ContractDiffReport:
    """Verify live FastAPI /openapi.json covers 85/85 V4.0 ops with zero breaking drift."""
    errors: list[str] = []
    b_ops = extract_operations(baseline)
    l_ops = extract_operations(live, strip_prefix=api_prefix)
    missing = sorted(set(b_ops) - set(l_ops))
    extra = sorted(set(l_ops) - set(b_ops))
    if missing:
        errors.append(f"Live OpenAPI missing {len(missing)} baseline ops: {missing}")

    for oid in sorted(set(b_ops) & set(l_ops)):
        bo, lo = b_ops[oid], l_ops[oid]
        if (bo.method, bo.path) != (lo.method, lo.path):
            errors.append(
                f"Live op '{oid}' route mismatch: "
                f"({bo.method} {bo.path}) vs ({lo.method} {lo.path})."
            )
        live_codes = tuple(c for c in lo.status_codes if c != "422")
        if bo.status_codes != live_codes:
            errors.append(
                f"Live op '{oid}' status mismatch: baseline={bo.status_codes} vs live={live_codes}."
            )

    _check_protected_schemas(live, baseline, errors, strict_exception_none=False)
    return ContractDiffReport(
        check_name="live_fastapi_openapi",
        errors=errors,
        extra_operations=extra,
        summary={
            "baseline_operations": len(b_ops),
            "live_operations": len(l_ops),
            "matched_v4_operations": len(set(b_ops) & set(l_ops)),
            "additive_operations": len(extra),
        },
    )


def _parse_mcp_catalog_metadata(catalog_path: Path) -> dict[str, tuple[str, str, str]]:
    """Extract TOOL_SPEC_METADATA dict from platform/src/mcp/catalog.py via stdlib ast."""
    tree = ast.parse(catalog_path.read_text(encoding="utf-8"), filename=str(catalog_path))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == "TOOL_SPEC_METADATA" and node.value is not None:
                parsed = ast.literal_eval(node.value)
                if isinstance(parsed, dict):
                    return {str(k): (str(v[0]), str(v[1]), str(v[2])) for k, v in parsed.items()}
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "TOOL_SPEC_METADATA":
                    parsed = ast.literal_eval(node.value)
                    if isinstance(parsed, dict):
                        return {
                            str(k): (str(v[0]), str(v[1]), str(v[2])) for k, v in parsed.items()
                        }
    raise ValueError(f"Could not locate TOOL_SPEC_METADATA in {catalog_path}.")


def diff_mcp_catalog(
    catalog_py_path: Path,
    mcp_baseline_path: Path,
    *,
    openapi_spec: Mapping[str, Any] | None = None,
) -> ContractDiffReport:
    """Compare platform/src/mcp/catalog.py metadata against raw docs/contracts/MCP.json."""
    errors: list[str] = []
    raw_tools = _load_json(mcp_baseline_path)
    if not isinstance(raw_tools, list):
        return ContractDiffReport(
            check_name="mcp_catalog_parity",
            errors=["docs/contracts/MCP.json root must be a JSON array."],
        )

    baseline_names = [
        str(entry["name"])
        for entry in raw_tools
        if isinstance(entry, Mapping) and "name" in entry
    ]
    for entry in raw_tools:
        if not isinstance(entry, Mapping):
            errors.append("Non-object entry in MCP.json.")
            continue
        schema = entry.get("inputSchema")
        if not isinstance(schema, Mapping) or schema.get("additionalProperties") is not False:
            errors.append(f"MCP tool '{entry.get('name')}' must set additionalProperties: false.")

    meta = _parse_mcp_catalog_metadata(catalog_py_path)
    missing = sorted(set(baseline_names) - set(meta))
    extra = sorted(set(meta) - set(baseline_names))
    if missing:
        errors.append(f"MCP catalog missing tools: {missing}")
    if extra:
        errors.append(f"MCP catalog contains extra tools: {extra}")
    if baseline_names != list(meta.keys()):
        errors.append("MCP catalog tool ordering differs from raw MCP.json.")

    if openapi_spec is not None:
        ops = extract_operations(openapi_spec)
        for name, (tier, method, path) in meta.items():
            op = ops.get(name)
            if op is None:
                errors.append(f"MCP tool '{name}' missing from OpenAPI operationIds.")
                continue
            if (op.method, op.path) != (method, path):
                errors.append(
                    f"MCP tool '{name}' route mismatch: "
                    f"({method} {path}) vs ({op.method} {op.path})."
                )
            if op.x_access != tier:
                errors.append(f"MCP tool '{name}' x-access mismatch: {tier!r} vs {op.x_access!r}.")

    return ContractDiffReport(
        check_name="mcp_catalog_parity",
        errors=errors,
        summary={
            "baseline_tools": len(baseline_names),
            "catalog_tools": len(meta),
        },
    )


def run_cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate OpenAPI 3.1 and MCP contract parity.")
    parser.add_argument("--baseline-openapi", type=Path, default=DEFAULT_BASELINE_OPENAPI)
    parser.add_argument("--strict-openapi", type=Path, default=DEFAULT_STRICT_OPENAPI)
    parser.add_argument("--live-openapi", type=Path, default=None)
    parser.add_argument("--baseline-mcp", type=Path, default=DEFAULT_BASELINE_MCP)
    parser.add_argument("--mcp-catalog", type=Path, default=DEFAULT_MCP_CATALOG_PY)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    baseline_spec = _load_json(args.baseline_openapi)
    strict_spec = _load_json(args.strict_openapi)
    reports = [
        diff_strict_openapi(strict_spec, baseline_spec),
        diff_mcp_catalog(args.mcp_catalog, args.baseline_mcp, openapi_spec=baseline_spec),
    ]
    if args.live_openapi is not None:
        reports.append(diff_live_openapi(_load_json(args.live_openapi), baseline_spec))

    all_ok = all(r.ok for r in reports)
    if args.as_json:
        print(json.dumps({"ok": all_ok, "reports": [r.to_dict() for r in reports]}, indent=2))
    else:
        for report in reports:
            status = "PASS" if report.ok else "FAIL"
            print(f"[{status}] {report.check_name}: {report.summary}")
            for err in report.errors:
                print(f"  - {err}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(run_cli())
