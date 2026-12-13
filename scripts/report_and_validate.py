#!/usr/bin/env python3
"""Stage 4: Single-Source-of-Truth (SSOT) report backfill, number reconciliation, and output_contract validator.

Capabilities:
1. Render a Markdown report template by filling {{metric_id}} or {{metric_id:.4f}} directly
   from computed JSON outputs (cleaning_audit_log.json, stats_results.json, sqlite_audit.json),
   producing backfill_manifest.json for zero-drift provenance.
2. Reconcile inline metric assertions (<!-- metric:ID=VALUE -->) in any report.md and numeric
   fields in result.json against computed JSON metrics within floating-point tolerance.
3. Validate /app/output/result.json against /input/case.json output_contract, strict JSON rules
   (no NaN/Infinity), case_id match, provenance fields, and existence of referenced artifact files.
4. Generate a standalone runnable reproduce.sh script recording input hashes and replay commands.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    collect_environment_info,
    ensure_dir,
    extract_contract_fields,
    read_json,
    sha256_file,
    utc_now_iso,
    write_json,
)

PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.\-]+)(?::([^}]+))?\s*\}\}")
INLINE_CLAIM_RE = re.compile(r"<!--\s*metric:([A-Za-z0-9_.\-]+)\s*=\s*([^\s>]+)\s*-->")


def load_merged_metrics(paths: List[Path]) -> Tuple[Dict[str, Any], Dict[str, str], List[Dict[str, Any]]]:
    """Merge flat `metrics` dicts from one or more JSON stage outputs."""
    merged: Dict[str, Any] = {}
    metric_sources: Dict[str, str] = {}
    source_files: List[Dict[str, Any]] = []

    for p in paths:
        if not p.exists():
            continue
        data = read_json(p)
        source_files.append({"path": str(p.resolve()), "sha256": sha256_file(p)})
        m = data.get("metrics") if isinstance(data, dict) else None
        if isinstance(m, dict):
            for k, v in m.items():
                merged[str(k)] = v
                metric_sources[str(k)] = str(p.name)
    return merged, metric_sources, source_files


def format_metric_value(val: Any, fmt_spec: Optional[str]) -> str:
    if val is None:
        return "N/A"
    if fmt_spec:
        try:
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return format(val, fmt_spec.strip())
            return format(float(val), fmt_spec.strip())
        except Exception:
            return str(val)
    if isinstance(val, float):
        if abs(val) > 0 and abs(val) < 1e-4:
            return f"{val:.3e}"
        return f"{val:.4f}".rstrip("0").rstrip(".") if "." in f"{val:.4f}" else str(val)
    return str(val)


def render_ssot_report(
    template_path: Path,
    report_out: Path,
    metrics: Dict[str, Any],
    metric_sources: Dict[str, str],
    source_files: List[Dict[str, Any]],
) -> Dict[str, Any]:
    template_text = template_path.read_text(encoding="utf-8-sig")
    substitutions: List[Dict[str, Any]] = []
    missing_metrics: List[str] = []

    def _replace(match: re.Match[str]) -> str:
        metric_id = match.group(1)
        fmt_spec = match.group(2)
        if metric_id not in metrics:
            missing_metrics.append(metric_id)
            return f"[MISSING_METRIC:{metric_id}]"
        raw_val = metrics[metric_id]
        rendered = format_metric_value(raw_val, fmt_spec)
        substitutions.append(
            {
                "metric_id": metric_id,
                "format_spec": fmt_spec,
                "raw_value": raw_val,
                "rendered_text": rendered,
                "source_file": metric_sources.get(metric_id),
            }
        )
        return rendered

    rendered_text = PLACEHOLDER_RE.sub(_replace, template_text)
    ensure_dir(report_out.parent)
    report_out.write_text(rendered_text, encoding="utf-8")

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": utc_now_iso(),
        "template_path": str(template_path.resolve()),
        "template_sha256": sha256_file(template_path),
        "report_path": str(report_out.resolve()),
        "report_sha256": sha256_file(report_out),
        "metric_sources": source_files,
        "substitutions_count": len(substitutions),
        "missing_metrics": sorted(set(missing_metrics)),
        "substitutions": substitutions,
    }
    return manifest


def values_match(reported: Any, truth: Any, rtol: float = 1e-3, atol: float = 1e-3) -> Tuple[bool, str]:
    if truth is None and (reported is None or str(reported).upper() in ("N/A", "NULL", "NONE")):
        return True, "both_null"
    try:
        r_num = float(reported)
        t_num = float(truth)
        if not (math.isfinite(r_num) and math.isfinite(t_num)):
            return False, "non_finite"
        diff = abs(r_num - t_num)
        tol = max(atol, rtol * abs(t_num))
        if diff <= tol:
            return True, f"numeric_match (diff={diff:.6g} <= tol={tol:.6g})"
        return False, f"numeric_drift (reported={r_num}, truth={t_num}, diff={diff:.6g} > tol={tol:.6g})"
    except (TypeError, ValueError):
        ok = str(reported).strip() == str(truth).strip()
        return ok, "exact_string_match" if ok else f"string_mismatch (reported={reported!r}, truth={truth!r})"


def reconcile_report_and_metrics(
    report_path: Optional[Path],
    result_data: Optional[Dict[str, Any]],
    metrics: Dict[str, Any],
    rtol: float = 1e-3,
    atol: float = 1e-3,
) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []

    if report_path and report_path.exists():
        text = report_path.read_text(encoding="utf-8-sig")
        unresolved = re.findall(r"\[MISSING_METRIC:[^\]]+\]|\{\{[^}]+\}\}", text)
        for u in unresolved:
            mismatches.append({"location": "report.md", "issue": "unresolved_placeholder", "detail": u})

        for m in INLINE_CLAIM_RE.finditer(text):
            mid, val_str = m.group(1), m.group(2)
            if mid not in metrics:
                mismatches.append({"location": "report.md", "metric_id": mid, "issue": "unknown_metric_id", "reported": val_str})
                continue
            ok, reason = values_match(val_str, metrics[mid], rtol=rtol, atol=atol)
            rec = {"location": "report.md", "metric_id": mid, "reported": val_str, "truth": metrics[mid], "passed": ok, "reason": reason}
            checks.append(rec)
            if not ok:
                mismatches.append(rec)

    if isinstance(result_data, dict):
        for key_container in ("metrics", "key_metrics"):
            sub = result_data.get(key_container)
            if isinstance(sub, dict):
                for mid, rval in sub.items():
                    if mid in metrics:
                        ok, reason = values_match(rval, metrics[mid], rtol=rtol, atol=atol)
                        rec = {"location": f"result.json.{key_container}", "metric_id": mid, "reported": rval, "truth": metrics[mid], "passed": ok, "reason": reason}
                        checks.append(rec)
                        if not ok:
                            mismatches.append(rec)

    return {
        "passed": len(mismatches) == 0,
        "checks_count": len(checks),
        "mismatch_count": len(mismatches),
        "checks": checks,
        "mismatches": mismatches,
    }


def collect_referenced_paths(obj: Any, base_dir: Path, found: List[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str) and (
                kl.endswith("_path")
                or kl.endswith("_file")
                or kl in ("path", "file", "figure", "report", "cleaned_data", "script")
                or v.startswith("/app/output/")
            ):
                found.append(v)
            else:
                collect_referenced_paths(v, base_dir, found)
    elif isinstance(obj, list):
        for item in obj:
            collect_referenced_paths(item, base_dir, found)


def validate_result_contract(
    result_path: Path,
    case_json_path: Optional[Path],
    output_dir: Path,
    metrics: Dict[str, Any],
    report_path: Optional[Path],
) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []

    if not result_path.exists():
        return {"passed": False, "errors": [f"result.json does not exist at {result_path}"], "warnings": []}

    raw_text = result_path.read_text(encoding="utf-8-sig")
    # Strict RFC 8259 check: reject bare NaN / Infinity
    try:
        def _reject_const(c: str) -> Any:
            raise ValueError(f"Invalid non-standard JSON constant: {c}")

        result_data = json.loads(raw_text, parse_constant=_reject_const)
    except Exception as exc:
        return {"passed": False, "errors": [f"Strict JSON parse failed: {exc}"], "warnings": []}

    if not isinstance(result_data, dict):
        return {"passed": False, "errors": ["result.json top-level value must be a JSON object"], "warnings": []}

    # Check case.json contract if provided
    expected_case_id = None
    required_fields: List[str] = ["case_id"]
    if case_json_path and case_json_path.exists():
        case_data = read_json(case_json_path)
        contract = extract_contract_fields(case_data)
        expected_case_id = contract.get("case_id")
        required_fields = contract.get("required_fields") or ["case_id"]

    actual_case_id = result_data.get("case_id")
    if not actual_case_id:
        errors.append("Missing or empty 'case_id' in result.json.")
    elif expected_case_id and str(actual_case_id) != str(expected_case_id):
        errors.append(f"case_id mismatch: result.json has {actual_case_id!r}, case.json expects {expected_case_id!r}.")

    status_val = str(result_data.get("status", "")).lower()
    if status_val not in ("ok", "complete", "completed", "success", "partial", "failed", "in_progress"):
        warnings.append(f"Unusual or missing status value: {result_data.get('status')!r} (recommended: 'complete' or 'partial').")
    if status_val == "in_progress":
        errors.append("result.json still has status='in_progress' (Stage 0 checkpoint was not finalized).")
    if status_val == "partial" and not result_data.get("limits"):
        errors.append("status='partial' requires a non-empty 'limits' explanation.")

    missing_fields = [f for f in required_fields if f not in result_data]
    null_fields = [f for f in required_fields if (f in result_data and result_data[f] is None)]
    if missing_fields:
        errors.append(f"Missing required output_contract field(s): {missing_fields}")
    if null_fields:
        if status_val == "partial":
            warnings.append(f"Null required field(s) under partial status: {null_fields}")
        else:
            errors.append(f"Required output_contract field(s) are null: {null_fields}")

    # Recommended provenance / honesty fields
    for rec_key in ("sources", "uncertainty", "change_records"):
        if rec_key not in result_data or not result_data[rec_key]:
            warnings.append(f"Recommended provenance field '{rec_key}' is missing or empty.")

    # Verify referenced file paths exist on disk
    ref_paths: List[str] = []
    collect_referenced_paths(result_data, output_dir, ref_paths)
    missing_artifacts: List[str] = []
    for rp in sorted(set(ref_paths)):
        if rp.startswith(("http://", "https://", "sqlite://")):
            continue
        p = Path(rp)
        candidate = p if p.is_absolute() else (output_dir / p)
        if not candidate.exists():
            # Also try sibling /app/work fallback check only for reporting
            missing_artifacts.append(rp)
    if missing_artifacts:
        warnings.append(f"Referenced file path(s) not found on disk: {missing_artifacts[:10]}")

    reconciliation = reconcile_report_and_metrics(report_path, result_data, metrics)
    if not reconciliation["passed"]:
        errors.append(f"Numeric reconciliation failed with {reconciliation['mismatch_count']} mismatch(es).")

    return {
        "schema_version": SCHEMA_VERSION,
        "validated_at_utc": utc_now_iso(),
        "passed": len(errors) == 0,
        "result_path": str(result_path.resolve()),
        "case_id": actual_case_id,
        "expected_case_id": expected_case_id,
        "required_fields_checked": required_fields,
        "errors": errors,
        "warnings": warnings,
        "reconciliation": reconciliation,
    }


def emit_reproduce_script(out_path: Path, commands: List[str], raw_snapshots_json: Optional[Path]) -> Path:
    env = collect_environment_info()
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "",
        f"# Auto-generated reproducible analysis replay script ({SCHEMA_VERSION})",
        f"# Generated UTC: {env['timestamp_utc']}",
        f"# Python: {env['python_version']} | SQLite: {env['sqlite3_version']}",
        f"# Packages: {json.dumps(env['packages'], sort_keys=True)}",
        "",
    ]
    if raw_snapshots_json and raw_snapshots_json.exists():
        snap = read_json(raw_snapshots_json)
        lines.append("# Recorded raw input SHA-256 checksums:")
        for item in snap.get("files", []):
            lines.append(f"#   {item.get('sha256')}  {item.get('relative_path')}")
        lines.append("")

    for idx, cmd in enumerate(commands, start=1):
        lines.append(f"echo '[Step {idx}/{len(commands)}] Running: {cmd}'")
        lines.append(cmd)
        lines.append("")

    ensure_dir(out_path.parent)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 4: SSOT report backfill, reconciliation, and contract validation.")
    parser.add_argument("--metrics-json", type=Path, action="append", default=[], help="JSON file(s) containing a flat `metrics` dict.")
    parser.add_argument("--report-template", type=Path, default=None, help="Markdown template with {{metric_id}} placeholders.")
    parser.add_argument("--report-out", type=Path, default=None, help="Output path for rendered report.md.")
    parser.add_argument("--reconcile-report", type=Path, default=None, help="Existing report.md to check for numeric drift.")
    parser.add_argument("--result-json", type=Path, default=None, help="Path to /app/output/result.json to validate.")
    parser.add_argument("--case-json", type=Path, default=None, help="Path to /input/case.json with output_contract.")
    parser.add_argument("--output-dir", type=Path, default=Path("/app/output"), help="Output directory for validation & manifest files.")
    parser.add_argument("--commands-json", type=Path, default=None, help="JSON list of shell commands to emit into reproduce.sh.")
    parser.add_argument("--raw-snapshots", type=Path, default=None, help="Optional raw_snapshots.json to embed checksums in reproduce.sh.")
    parser.add_argument("--reproduce-out", type=Path, default=None, help="Output path for reproduce.sh.")
    args = parser.parse_args()

    ensure_dir(args.output_dir)
    metrics, metric_sources, source_files = load_merged_metrics(args.metrics_json)
    summary: Dict[str, Any] = {"status": "ok", "metrics_loaded": len(metrics)}
    exit_code = 0

    if args.report_template and args.report_out:
        bf = render_ssot_report(args.report_template, args.report_out, metrics, metric_sources, source_files)
        write_json(args.output_dir / "backfill_manifest.json", bf)
        summary["report_rendered"] = str(args.report_out)
        summary["substitutions"] = bf["substitutions_count"]
        summary["missing_metrics"] = bf["missing_metrics"]
        if bf["missing_metrics"]:
            exit_code = 2

    if args.commands_json and args.reproduce_out:
        cmds = read_json(args.commands_json)
        if not isinstance(cmds, list):
            raise SystemExit("--commands-json must be a JSON array of command strings")
        emit_reproduce_script(args.reproduce_out, [str(c) for c in cmds], args.raw_snapshots)
        summary["reproduce_script"] = str(args.reproduce_out)

    target_report = args.reconcile_report or args.report_out
    if args.result_json:
        val = validate_result_contract(args.result_json, args.case_json, args.output_dir, metrics, target_report)
        write_json(args.output_dir / "validation_report.json", val)
        summary["validation_passed"] = val["passed"]
        summary["validation_errors"] = val["errors"]
        summary["validation_warnings"] = val["warnings"]
        if not val["passed"]:
            exit_code = 2
    elif target_report and target_report.exists():
        rec = reconcile_report_and_metrics(target_report, None, metrics)
        write_json(args.output_dir / "reconciliation_report.json", rec)
        summary["reconciliation_passed"] = rec["passed"]
        summary["reconciliation_mismatches"] = rec["mismatches"]
        if not rec["passed"]:
            exit_code = 2

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
