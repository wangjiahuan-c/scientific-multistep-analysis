#!/usr/bin/env python3
"""Stage 4: Namespaced SSOT report backfill, visible-number & claims reconciliation,
independent raw-record/SQL verification, and output_contract validation.

Key guarantees:
1. Primary vs sensitivity namespace isolation: colliding metric keys with differing values
   NEVER overwrite silently (strict API raises; CLI excludes ambiguous keys and warns).
2. Exact integer comparison (999 != 1000), display-precision continuous comparison, and
   unrounded direction / significance-threshold guards (0.0496 != 0.0504).
3. Prose scans and coverage gaps are advisory. A passed contract does not imply verified prose.
4. Question-driven claims ledger & independent raw-record/SQL recomputation (avoiding same-bug
   self-verification and detecting multi-table JOIN duplicate weighting).
5. Partial-delivery support: when one query or primary model fails, completed cleaning,
   descriptives, figures, and other answered questions still pass validation honestly.
"""

from __future__ import annotations

import argparse
import csv
from collections import Counter
import json
import math
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    collect_environment_info,
    ensure_dir,
    extract_contract_fields,
    sha256_file,
    utc_now_iso,
    write_json,
)

UNRESOLVED_RE = re.compile(r"\[MISSING_METRIC:[^\]]*\]|\{\{[^}]*\}\}")
PLACEHOLDER_RE = re.compile(r"\{\{\s*([\w.\-]+)(?::([^}]+))?\s*\}\}")
INLINE_CLAIM_RE = re.compile(r"<!--\s*metric:([\w.\-]+)\s*=\s*([^\s>]+)\s*-->")

INT_METRIC_SUFFIXES = (
    ".n",
    ".n_rows",
    ".n_columns",
    ".n_used",
    ".n_total",
    ".n_missing",
    ".n_excluded",
    ".n_remaining",
    ".row_count",
    ".count",
    ".df",
    ".df1",
    ".table_count",
    ".view_count",
    ".fk_violation_count",
    ".queries_executed",
    ".queries_succeeded",
    ".final_rows",
    ".raw_rows",
)
DIRECTIONAL_TOKENS = (
    "mean_diff",
    "median_diff",
    "delta",
    "diff",
    "cohens_d",
    "hedges_g",
    "pearson_r",
    "spearman_rho",
    "kendall_tau",
    "rank_biserial",
    "slope",
    "coef",
    "effect",
)
PVALUE_RE = re.compile(r"(?:^|[._])(?:p|pvalue|p_val|p_value|p_raw|p_holm|p_fdr(?:_bh)?|p_adj)$", re.IGNORECASE)
P_SUFFIX_ALIASES = {
    "p_bh": "p_fdr_bh", "p_value_adj": "p_adj", "p_adjusted": "p_adj",
    "padj": "p_adj", "pval": "p", "p-value": "p",
}

VISIBLE_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("n", re.compile(r"(?:\bn\s*=\s*|样本量\s*[=:为是]?\s*)(\d+)\b", re.IGNORECASE)),
    ("mean", re.compile(r"(?:\bmean\s*[=:]\s*|均值\s*[=:为是]?\s*)([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", re.IGNORECASE)),
    ("median", re.compile(r"(?:\bmedian\s*[=:]\s*|中位数\s*[=:为是]?\s*)([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", re.IGNORECASE)),
    ("p", re.compile(r"(?:\b(?:p(?:-value|_holm|_fdr(?:_bh)?|_adj)?|shapiro_p|levene_p)\s*[=]\s*)([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?\d+)?)", re.IGNORECASE)),
    ("mean_diff", re.compile(r"(?:\bmean[_\s]diff\s*[=:]\s*|均值差\s*[=:为是]?\s*)([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", re.IGNORECASE)),
]


class InvalidJSON(ValueError):
    pass


def read_json(path: Path) -> Any:
    """Reject non-finite numbers in all Stage 4 JSON inputs."""
    def finite(token: str) -> float:
        value = float(token)
        if not math.isfinite(value):
            raise InvalidJSON(f"Non-finite number {token} in {path}")
        return value

    return json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=finite, parse_float=finite)


class MetricCollisionError(ValueError):
    """Raised when multiple metric files define the same metric key with conflicting values."""

    def __init__(self, collisions: List[Dict[str, Any]]):
        self.collisions = collisions
        summary = "; ".join(
            f"{c['metric_id']}: " + " vs ".join(f"{e['source']}={e['value']!r}" for e in c["entries"])
            for c in collisions[:5]
        )
        super().__init__(
            f"Metric key collision detected (silent overwrite forbidden): {summary}. "
            "Namespace primary and sensitivity files separately (e.g. primary.n vs sensitivity.n or --metrics-json scope=file.json)."
        )


def _parse_metric_source_arg(item: Union[Path, str]) -> Tuple[Optional[str], Path]:
    if isinstance(item, Path):
        return None, item
    s = str(item)
    # Match explicit namespace=path (avoid confusing Windows drive letters like D:\...)
    m = re.match(r"^([A-Za-z][A-Za-z0-9_.\-]{1,})=(.+)$", s)
    if m:
        return m.group(1).strip(), Path(m.group(2).strip())
    return None, Path(s)


def _values_identical(a: Any, b: Any) -> bool:
    if type(a) is bool or type(b) is bool:
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if math.isnan(a) and math.isnan(b):
            return True
        return float(a) == float(b)
    return a == b


def load_merged_metrics_with_collisions(
    paths: Sequence[Union[Path, str]],
) -> Tuple[Dict[str, Any], Dict[str, str], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Order-invariant metric merge with explicit namespace support and zero silent overwrites."""
    parsed_items = [_parse_metric_source_arg(p) for p in paths]
    # Sort canonically by (resolved path, explicit scope) so behavior is 100% invariant to CLI file order
    existing_records: List[Tuple[str, Optional[str], Path]] = []
    for scope_override, p in parsed_items:
        if not p.exists():
            continue
        existing_records.append((str(p.resolve()), scope_override, p))
    existing_records.sort(key=lambda x: (x[0], x[1] or ""))

    entries_by_key: Dict[str, List[Dict[str, Any]]] = {}
    source_files: List[Dict[str, Any]] = []

    for res_path, scope_override, p in existing_records:
        data = read_json(p)
        file_scope = scope_override or (
            str(data.get("analysis_scope")).strip()
            if isinstance(data, dict) and data.get("analysis_scope")
            else None
        )
        source_files.append({
            "path": res_path,
            "name": p.name,
            "scope": file_scope,
            "sha256": sha256_file(p),
        })
        m = data.get("metrics") if isinstance(data, dict) else None
        if not isinstance(m, dict):
            continue
        for raw_k, v in m.items():
            k = str(raw_k)
            if scope_override and not k.startswith(f"{scope_override}."):
                k = f"{scope_override}.{k}"
            elif file_scope and file_scope != "primary" and not k.startswith(f"{file_scope}.") and not k.startswith("sensitivity."):
                k = f"{file_scope}.{k}"
            elif file_scope == "primary" and "." not in k:
                # Auto-namespace bare keys when file declares primary scope (e.g. primary.n)
                k = f"primary.{k}"
            entries_by_key.setdefault(k, []).append({"source": p.name, "path": res_path, "value": v})

    merged: Dict[str, Any] = {}
    metric_sources: Dict[str, str] = {}
    collisions: List[Dict[str, Any]] = []

    for k in sorted(entries_by_key.keys()):
        ents = entries_by_key[k]
        first_val = ents[0]["value"]
        if all(_values_identical(e["value"], first_val) for e in ents[1:]):
            merged[k] = first_val
            metric_sources[k] = ents[0]["source"]
        else:
            collisions.append({"metric_id": k, "entries": ents})

    return merged, metric_sources, source_files, collisions


def load_merged_metrics(
    paths: Sequence[Union[Path, str]],
    allow_collisions: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, str], List[Dict[str, Any]]]:
    """Merge metric JSONs without silent overwrite. Raises MetricCollisionError on value conflict."""
    merged, metric_sources, source_files, collisions = load_merged_metrics_with_collisions(paths)
    if collisions and not allow_collisions:
        raise MetricCollisionError(collisions)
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
        p_value = _numeric_pvalue(metric_id, raw_val)
        if p_value is not None and (fmt_spec or "").strip() in ("", ".8g"):
            displayed = float(rendered)
            if any((displayed < alpha) != (p_value < alpha) for alpha in (0.05, 0.01, 0.001)):
                rendered = repr(p_value)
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


def _is_integer_metric(truth: Any, metric_id: str) -> bool:
    if isinstance(truth, int) and not isinstance(truth, bool):
        return True
    mid = (metric_id or "").lower()
    return mid == "n" or any(mid.endswith(sfx) for sfx in INT_METRIC_SUFFIXES)


def _canonical_metric_id(metric_id: str) -> str:
    # Classify only. Keep source keys distinct for collisions, lookups and backfill.
    if metric_id == "sensor.P_raw" or metric_id.endswith(".sensor.P_raw"):
        return metric_id.removesuffix("P_raw") + "pressure_raw"
    lower = metric_id.lower()
    for alias, suffix in P_SUFFIX_ALIASES.items():
        if lower == alias or lower.endswith(("." + alias, "_" + alias)):
            return metric_id[:-len(alias)] + suffix
    return metric_id


def _is_pvalue_metric(metric_id: str) -> bool:
    return bool(PVALUE_RE.search(_canonical_metric_id(metric_id or "")))


def _numeric_pvalue(metric_id: str, value: Any) -> Optional[float]:
    if not _is_pvalue_metric(metric_id):
        return None
    if isinstance(value, str) and re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value.strip()):
        value = float(value)
    return value if isinstance(value, float) and math.isfinite(value) else None


def _is_directional_metric(metric_id: str) -> bool:
    mid = (metric_id or "").lower()
    return any(tok in mid for tok in DIRECTIONAL_TOKENS)


def _infer_display_tolerance(reported: Any) -> float:
    """Infer half-ULP rounding tolerance from displayed representation."""
    s = str(reported).strip()
    m_sci = re.fullmatch(r"[+-]?(\d+)(?:\.(\d+))?[eE]([+-]?\d+)", s)
    if m_sci:
        dec = len(m_sci.group(2) or "")
        exp = int(m_sci.group(3))
        return 0.5 * (10.0 ** (exp - dec)) + math.ulp(float(s))
    m_dec = re.fullmatch(r"[+-]?\d+\.(\d+)", s)
    if m_dec:
        dec = len(m_dec.group(1))
        return 0.5 * (10.0 ** (-dec)) + math.ulp(float(s))
    m_int = re.fullmatch(r"[+-]?\d+", s)
    if m_int:
        return 0.5 + 1e-9
    return 1e-6


def values_match(
    reported: Any,
    truth: Any,
    rtol: Optional[float] = None,
    atol: Optional[float] = None,
    metric_id: str = "",
) -> Tuple[bool, str]:
    """Strict scientific value comparator:
    - Integer/count metrics require exact equality (999 != 1000).
    - Continuous metrics use display-precision half-ULP tolerance (or explicit workorder tol).
    - Signed effects/differences reject sign flips on unrounded values.
    - P-values reject threshold crossings across alpha in {0.05, 0.01, 0.001} (0.0496 != 0.0504).
    """
    if truth is None and (reported is None or str(reported).upper() in ("N/A", "NULL", "NONE")):
        return True, "both_null"
    if isinstance(truth, bool):
        ok = str(reported).strip().lower() == str(truth).lower()
        return ok, "bool_match" if ok else f"bool_mismatch (reported={reported!r}, truth={truth!r})"
    try:
        r_num = float(reported)
        t_num = float(truth)
        if not (math.isfinite(r_num) and math.isfinite(t_num)):
            return False, "non_finite"
    except (TypeError, ValueError):
        ok = str(reported).strip() == str(truth).strip()
        return ok, "exact_string_match" if ok else f"string_mismatch (reported={reported!r}, truth={truth!r})"

    # 1. Exact integer comparison for counts / sample sizes / degrees of freedom
    if _is_integer_metric(truth, metric_id) and rtol is None and atol is None:
        if abs(r_num - t_num) == 0.0 and float(r_num).is_integer():
            return True, "exact_integer_match"
        return False, f"integer_mismatch (reported={reported}, truth={truth}, exact comparison required)"

    # 2. Direction guard on unrounded signed estimates
    if _is_directional_metric(metric_id) and t_num != 0.0:
        if (r_num > 0 and t_num < 0) or (r_num < 0 and t_num > 0) or (r_num == 0 and abs(t_num) > 1e-12):
            return False, f"direction_flip (reported={r_num}, truth={t_num} have opposite signs)"

    # 3. Significance-threshold guard on unrounded p-values
    if _is_pvalue_metric(metric_id):
        for alpha in (0.05, 0.01, 0.001):
            if (r_num < alpha) != (t_num < alpha):
                return False, f"significance_threshold_flip at alpha={alpha} (reported={r_num}, truth={t_num})"

    # 4. Tolerance comparison (explicit workorder tolerance OR inferred display precision)
    diff = abs(r_num - t_num)
    if rtol is not None or atol is not None:
        tol = max(float(atol or 0.0), float(rtol or 0.0) * abs(t_num))
    else:
        tol = _infer_display_tolerance(reported)

    if diff <= tol:
        return True, f"numeric_match (diff={diff:.6g} <= tol={tol:.6g})"
    return False, f"numeric_drift (reported={reported}, truth={truth}, diff={diff:.6g} > tol={tol:.6g})"


def _resolve_primary_metric(metrics: Dict[str, Any], kind: str) -> List[Tuple[str, Any]]:
    """Candidate values for advisory prose matching across all analysis scopes."""
    suffixes = ("n", "n_used", "n_rows", "n_remaining") if kind == "n" else (kind,)
    return [(k, v) for k, v in sorted(metrics.items())
            if (_is_pvalue_metric(k) if kind == "p" else k.lower().split(".")[-1] in suffixes)]


def reconcile_report_and_metrics(
    report_path: Optional[Path],
    result_data: Optional[Dict[str, Any]],
    metrics: Dict[str, Any],
    rtol: Optional[float] = None,
    atol: Optional[float] = None,
    backfill_manifest_path: Optional[Path] = None,
    claims: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    uncovered_visible_numbers: List[Dict[str, Any]] = []
    coverage_status = "verified"

    def record_explicit(rec: Dict[str, Any]) -> None:
        checks.append(rec)
        if not rec["passed"]:
            if type(rec["truth"]) in (int, float) or _numeric_pvalue(rec["metric_id"], rec["truth"]) is not None:
                mismatches.append(rec)
            else:
                warnings.append({**rec, "issue": "text_claim_mismatch"})

    if report_path and report_path.exists():
        text = report_path.read_text(encoding="utf-8-sig")
        lines = text.splitlines()
        unresolved = UNRESOLVED_RE.findall(text)
        for u in unresolved:
            mismatches.append({"location": "report.md", "issue": "unresolved_placeholder", "detail": u})

        # 1. Reconcile inline <!-- metric:ID=VALUE --> assertions
        marker_lines: set[int] = set()
        for line_no, line in enumerate(lines, start=1):
            for m in INLINE_CLAIM_RE.finditer(line):
                marker_lines.add(line_no)
                mid, val_str = m.group(1), m.group(2)
                if mid not in metrics:
                    warnings.append({"location": f"report.md:L{line_no}", "metric_id": mid, "issue": "unknown_metric_id", "reported": val_str})
                    continue
                ok, reason = values_match(val_str, metrics[mid], rtol=rtol, atol=atol, metric_id=mid)
                rec = {
                    "location": f"report.md:L{line_no}",
                    "metric_id": mid,
                    "reported": val_str,
                    "truth": metrics[mid],
                    "passed": ok,
                    "reason": reason,
                }
                record_explicit(rec)

        # 2. Verify backfill_manifest.json if present (catches manual post-render edits!)
        bf_path = backfill_manifest_path
        if bf_path is None:
            cand_bf = report_path.parent / "backfill_manifest.json"
            if cand_bf.exists():
                bf_path = cand_bf
        manifest_verified_texts: set[str] = set()
        if bf_path and bf_path.exists():
            try:
                bf_obj = read_json(bf_path)
                edited = bf_obj.get("report_sha256") and bf_obj["report_sha256"] != sha256_file(report_path)
                if edited:
                    numbers = Counter(re.findall(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", text))
                    warnings.append({
                        "location": "report.md",
                        "issue": "report_modified_after_backfill",
                        "detail": "report.md SHA-256 differs from backfill_manifest.json; re-render or reconcile all visible numbers.",
                    })
                for sub in bf_obj.get("substitutions", []):
                    mid = sub.get("metric_id")
                    rtxt = str(sub.get("rendered_text"))
                    manifest_verified_texts.add(rtxt)
                    if mid in metrics:
                        ok, reason = values_match(rtxt, metrics[mid], rtol=rtol, atol=atol, metric_id=mid)
                        if "raw_value" in sub and not _values_identical(sub["raw_value"], metrics[mid]):
                            ok, reason = False, "backfill raw_value differs from source metric"
                        present_in_text = rtxt in text
                        if edited and re.fullmatch(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", rtxt):
                            numbers[rtxt] -= 1
                            present_in_text = numbers[rtxt] >= 0
                        if not present_in_text:
                            ok = False
                            reason = f"backfilled text {rtxt!r} no longer found in report.md"
                        rec = {
                            "location": "report.md(backfill_manifest)",
                            "metric_id": mid,
                            "reported": rtxt,
                            "truth": metrics[mid],
                            "passed": ok,
                            "reason": reason,
                        }
                        record_explicit(rec)
                    else:
                        warnings.append({"location": str(bf_path), "issue": "unknown_metric_id", "metric_id": mid})
            except ValueError as exc:
                mismatches.append({"location": str(bf_path), "issue": "invalid_backfill_manifest", "detail": str(exc)})

        # 3. Scan visible prose & table numeric assertions on lines WITHOUT inline markers
        for line_no, line in enumerate(lines, start=1):
            if line_no in marker_lines:
                continue
            for kind, pat in VISIBLE_PATTERNS:
                for vm in pat.finditer(line):
                    val_str = vm.group(1)
                    cands = _resolve_primary_metric(metrics, kind)
                    if kind == "p":
                        label = vm.group(0).split("=")[0].strip().lower()
                        if label not in ("p", "p-value"):
                            cands = [(k, v) for k, v in cands if k.lower().endswith((label, label + "_bh"))]
                    if cands:
                        location = f"report.md:L{line_no}(visible:{kind})"
                        for mid, tval in cands:
                            ok, reason = values_match(val_str, tval, rtol=rtol, atol=atol, metric_id=mid)
                            if ok:
                                checks.append({"location": location, "metric_id": mid, "reported": val_str,
                                               "truth": tval, "passed": True, "reason": reason,
                                               "excerpt": line.strip()[:120]})
                                break
                        else:
                            # An unbound number has no single authoritative metric ID.
                            rec = {"location": location, "issue": "visible_prose_mismatch",
                                   "reported": val_str, "passed": False, "excerpt": line.strip()[:120]}
                            checks.append(rec)
                            warnings.append(rec)
                    else:
                        uncovered_visible_numbers.append({
                            "location": f"report.md:L{line_no}",
                            "kind": kind,
                            "token": val_str,
                            "excerpt": line.strip()[:120],
                        })

            # Also locate bare unmarked numbers if the entire report has no markers & no backfill manifest
            if not marker_lines and not manifest_verified_texts:
                for bare in re.finditer(r"(?<![A-Za-z0-9_.\-])([+-]?\d+(?:\.\d+)?)(?![A-Za-z0-9_.\-])", line):
                    tok = bare.group(1)
                    if not any(u["location"] == f"report.md:L{line_no}" and u["token"] == tok for u in uncovered_visible_numbers):
                        uncovered_visible_numbers.append({
                            "location": f"report.md:L{line_no}",
                            "kind": "bare_number",
                            "token": tok,
                            "excerpt": line.strip()[:120],
                        })

    # 4. Reconcile result.json metrics / key_metrics
    if isinstance(result_data, dict):
        for key_container in ("metrics", "key_metrics"):
            sub = result_data.get(key_container)
            if isinstance(sub, dict):
                for mid, rval in sub.items():
                    if mid in metrics:
                        ok, reason = values_match(rval, metrics[mid], rtol=rtol, atol=atol, metric_id=mid)
                        rec = {
                            "location": f"result.json.{key_container}",
                            "metric_id": mid,
                            "reported": rval,
                            "truth": metrics[mid],
                            "passed": ok,
                            "reason": reason,
                        }
                        checks.append(rec)
                        if not ok:
                            warnings.append({**rec, "issue": "structured_claim_mismatch"})

    # 5. Reconcile structured question/claims ledger (if passed or inside result_data["questions"])
    claim_list = claims if claims is not None else (
        result_data.get("questions") if isinstance(result_data, dict) and isinstance(result_data.get("questions"), list) else []
    )
    for cl in claim_list:
        if not isinstance(cl, dict):
            continue
        qid = str(cl.get("question_id") or "unknown_q")
        st = str(cl.get("status") or "").lower()
        if st in ("unanswerable", "failed", "blocked"):
            if not cl.get("unanswerable_reason") and not cl.get("limits"):
                warnings.append({
                    "location": f"claims.{qid}",
                    "issue": "missing_unanswerable_reason",
                    "detail": f"Question '{qid}' has status='{st}' without concrete unanswerable_reason.",
                })
            else:
                checks.append({
                    "location": f"claims.{qid}",
                    "metric_id": f"{qid}.status",
                    "reported": st,
                    "truth": "honest_unanswerable_with_reason",
                    "passed": True,
                    "reason": str(cl.get("unanswerable_reason") or cl.get("limits")),
                })
            continue

        # Answered question: check denominator, unrounded estimate, and comparison direction against metrics
        if "primary_n_metric" in cl and "reported_n" in cl:
            mid = cl["primary_n_metric"]
            if mid in metrics:
                ok, reason = values_match(cl["reported_n"], metrics[mid], metric_id=mid)
                rec = {"location": f"claims.{qid}.n", "metric_id": mid, "reported": cl["reported_n"], "truth": metrics[mid], "passed": ok, "reason": reason}
                checks.append(rec)
                if not ok:
                    warnings.append({**rec, "issue": "structured_claim_mismatch"})
        if "primary_estimate_metric" in cl and "unrounded_estimate" in cl:
            mid = cl["primary_estimate_metric"]
            if mid in metrics:
                ok, reason = values_match(cl["unrounded_estimate"], metrics[mid], rtol=rtol, atol=atol, metric_id=mid)
                rec = {"location": f"claims.{qid}.estimate", "metric_id": mid, "reported": cl["unrounded_estimate"], "truth": metrics[mid], "passed": ok, "reason": reason}
                checks.append(rec)
                if not ok:
                    warnings.append({**rec, "issue": "structured_claim_mismatch"})
        if "primary_direction_metric" in cl and "comparison_direction" in cl:
            mid = cl["primary_direction_metric"]
            if mid in metrics:
                ok = str(cl["comparison_direction"]).strip() == str(metrics[mid]).strip()
                rec = {
                    "location": f"claims.{qid}.direction",
                    "metric_id": mid,
                    "reported": cl["comparison_direction"],
                    "truth": metrics[mid],
                    "passed": ok,
                    "reason": "direction_match" if ok else f"direction_flip (claimed={cl['comparison_direction']!r}, truth={metrics[mid]!r})",
                }
                checks.append(rec)
                if not ok:
                    warnings.append({**rec, "issue": "structured_claim_mismatch"})

    if mismatches:
        coverage_status = "mismatch"
    elif report_path and report_path.exists() and not any(c["location"].startswith("report.md") for c in checks):
        coverage_status = "unverified_zero_checks"
        warnings.append({"location": "report.md", "issue": coverage_status,
                         "detail": "No report claim was checked against a computed metric."})
    elif warnings or uncovered_visible_numbers:
        coverage_status = "partial_uncovered"

    return {
        "passed": not mismatches,
        "warnings": warnings,
        "coverage_status": coverage_status,
        "checks_count": len(checks),
        "mismatch_count": len(mismatches),
        "uncovered_visible_count": len(uncovered_visible_numbers),
        "uncovered_visible_numbers": uncovered_visible_numbers[:25],
        "checks": checks,
        "mismatches": mismatches,
    }


def independent_raw_verification(raw_spec: Dict[str, Any], metrics: Dict[str, Any]) -> Dict[str, Any]:
    """Independently recompute primary denominators, means, mean_diff, and direction directly from
    raw CSV or read-only SQLite using Python stdlib only (no reuse of clean_and_audit/stat_analyze).
    Also detects multi-table JOIN duplicate weighting when sample_unit_col is provided.
    """
    checks: List[Dict[str, Any]] = []
    mismatches: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    specs = raw_spec.get("verifications") if isinstance(raw_spec.get("verifications"), list) else [raw_spec]

    for idx, item in enumerate(specs):
        name = str(item.get("name") or f"raw_check_{idx + 1}")
        src_type = str(item.get("source_type") or "csv").lower()
        rows: List[Dict[str, Any]] = []

        try:
            if src_type == "sqlite":
                db_path = Path(item["db_path"])
                sql = str(item["sql"])
                uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True)
                try:
                    conn.execute("PRAGMA query_only = ON;")
                    cur = conn.execute(sql)
                    cols = [d[0] for d in (cur.description or [])]
                    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                finally:
                    conn.close()
            else:
                csv_path = Path(item["csv_path"])
                with csv_path.open("r", encoding=item.get("encoding", "utf-8-sig"), newline="") as f:
                    rows = list(csv.DictReader(f, delimiter=item.get("delimiter", ",")))
        except (OSError, sqlite3.Error, KeyError, csv.Error, UnicodeError) as exc:
            warnings.append({"location": f"independent_raw.{name}", "issue": "raw_unavailable", "detail": str(exc)})
            continue

        # Optional filter dict {col: value}
        flt = item.get("filter") or {}
        if flt:
            rows = [r for r in rows if all(str(r.get(k, "")).strip() == str(v).strip() for k, v in flt.items())]

        raw_row_count = len(rows)
        unit_col = item.get("sample_unit_col")
        if unit_col and rows and unit_col not in rows[0]:
            warnings.append({"location": f"independent_raw.{name}", "issue": "missing_sample_unit_col", "detail": unit_col})
            continue
        units = [r[unit_col] for r in rows if r.get(unit_col) not in (None, "")] if unit_col else []
        distinct_units = len(set(units)) if unit_col else raw_row_count
        if len(units) > distinct_units:
            warnings.append({
                "location": f"independent_raw.{name}",
                "issue": "duplicate_weighting_detected",
                "detail": (
                    f"Source returned {raw_row_count} rows for only {distinct_units} distinct '{unit_col}' units; "
                    "parent-level statistics computed without entity-grain deduplication/pre-aggregation are duplicate-weighted."
                ),
                "raw_row_count": raw_row_count,
                "distinct_sample_units": distinct_units,
            })

        # Verify denominator metric
        n_metric = item.get("n_metric_id")
        if n_metric and n_metric in metrics:
            expected_n = distinct_units if unit_col else raw_row_count
            ok, reason = values_match(metrics[n_metric], expected_n, metric_id=n_metric)
            rec = {
                "location": f"independent_raw.{name}.n",
                "metric_id": n_metric,
                "pipeline_value": metrics[n_metric],
                "independent_raw_value": expected_n,
                "passed": ok,
                "reason": reason,
            }
            checks.append(rec)
            if not ok:
                mismatches.append(rec)

        # Use the supplied query grain; do not silently select one child row per parent.
        target_col = item.get("target_col")
        group_col = item.get("group_col")
        if target_col:
            def _to_float(v: Any) -> Optional[float]:
                try:
                    x = float(v)
                    return x if math.isfinite(x) else None
                except (TypeError, ValueError):
                    return None

            vals = [_to_float(r.get(target_col)) for r in rows]
            vals = [v for v in vals if v is not None]
            if vals:
                indep_mean = sum(vals) / len(vals)
                mean_mid = item.get("mean_metric_id")
                if mean_mid and mean_mid in metrics:
                    ok, reason = values_match(metrics[mean_mid], indep_mean, atol=1e-4, rtol=0.0, metric_id=mean_mid)
                    rec = {
                        "location": f"independent_raw.{name}.mean",
                        "metric_id": mean_mid,
                        "pipeline_value": metrics[mean_mid],
                        "independent_raw_value": indep_mean,
                        "passed": ok,
                        "reason": reason,
                    }
                    checks.append(rec)
                    if not ok:
                        mismatches.append(rec)

            if group_col:
                by_g: Dict[str, List[float]] = {}
                for r in rows:
                    gv = r.get(group_col)
                    fv = _to_float(r.get(target_col))
                    if gv not in (None, "") and fv is not None:
                        by_g.setdefault(str(gv), []).append(fv)
                g_names = sorted(by_g.keys())
                if len(g_names) == 2:
                    g1, g2 = g_names[0], g_names[1]
                    indep_diff = (sum(by_g[g1]) / len(by_g[g1])) - (sum(by_g[g2]) / len(by_g[g2]))
                    indep_dir = f"{g1} > {g2}" if indep_diff > 0 else (f"{g1} < {g2}" if indep_diff < 0 else f"{g1} == {g2}")
                    diff_mid = item.get("mean_diff_metric_id")
                    if diff_mid and diff_mid in metrics:
                        ok, reason = values_match(metrics[diff_mid], indep_diff, atol=1e-4, rtol=0.0, metric_id=diff_mid)
                        rec = {
                            "location": f"independent_raw.{name}.mean_diff",
                            "metric_id": diff_mid,
                            "pipeline_value": metrics[diff_mid],
                            "independent_raw_value": indep_diff,
                            "passed": ok,
                            "reason": reason,
                        }
                        checks.append(rec)
                        if not ok:
                            mismatches.append(rec)
                    dir_mid = item.get("direction_metric_id")
                    if dir_mid and dir_mid in metrics:
                        ok = str(metrics[dir_mid]).strip() == indep_dir
                        rec = {
                            "location": f"independent_raw.{name}.direction",
                            "metric_id": dir_mid,
                            "pipeline_value": metrics[dir_mid],
                            "independent_raw_value": indep_dir,
                            "passed": ok,
                            "reason": "direction_match" if ok else f"direction_flip (pipeline={metrics[dir_mid]!r}, raw={indep_dir!r})",
                        }
                        checks.append(rec)
                        if not ok:
                            warnings.append({**rec, "issue": "direction_mismatch"})

    if not checks:
        warnings.append({"issue": "unverified_zero_checks", "location": "independent_raw"})
    return {
        "warnings": warnings,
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
    metric_collisions: Optional[List[Dict[str, Any]]] = None,
    raw_verify_spec: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []

    if metric_collisions:
        for col in metric_collisions:
            entries_str = ", ".join(f"{e['source']}={e['value']!r}" for e in col["entries"])
            warnings.append(
                f"Metric key collision for '{col['metric_id']}' ({entries_str}); "
                "primary and sensitivity metrics must be namespaced separately."
            )

    if not result_path.exists():
        return {"passed": False, "errors": errors + [f"result.json does not exist at {result_path}"], "warnings": []}

    try:
        result_data = read_json(result_path)
    except ValueError as exc:
        return {"passed": False, "errors": [f"Strict JSON parse failed: {exc}"], "warnings": warnings}

    if not isinstance(result_data, dict):
        return {"passed": False, "errors": errors + ["result.json top-level value must be a JSON object"], "warnings": []}

    for token in UNRESOLVED_RE.findall(json.dumps(result_data, ensure_ascii=False)):
        errors.append(f"Unresolved placeholder in result.json: {token}")

    expected_case_id = None
    required_fields: List[str] = ["case_id"]
    if case_json_path and case_json_path.exists():
        case_data = read_json(case_json_path)
        contract = extract_contract_fields(case_data)
        expected_case_id = contract.get("case_id")
        required_fields = contract.get("required_fields") or ["case_id"]

    actual_case_id = result_data.get("case_id")
    if not actual_case_id or not str(actual_case_id).strip():
        errors.append("Missing or empty 'case_id' in result.json.")
    elif expected_case_id and str(actual_case_id) != str(expected_case_id):
        errors.append(f"case_id mismatch: result.json has {actual_case_id!r}, case.json expects {expected_case_id!r}.")

    status_val = str(result_data.get("status", "")).strip().lower()
    if status_val not in ("ok", "complete", "completed", "success", "partial", "failed", "in_progress"):
        warnings.append(f"Unusual or missing status value: {result_data.get('status')!r} (recommended: 'complete' or 'partial').")
    if status_val == "in_progress":
        errors.append("result.json still has status='in_progress' (Stage 0 checkpoint was not finalized).")
    if status_val == "partial" and not result_data.get("limits"):
        warnings.append("status='partial' requires a non-empty 'limits' explanation.")

    missing_fields = [f for f in required_fields if f not in result_data]
    null_fields = [f for f in required_fields if (f in result_data and result_data[f] is None)]
    if missing_fields:
        errors.append(f"Missing required output_contract field(s): {missing_fields}")
    if null_fields:
        if status_val == "partial":
            warnings.append(f"Null required field(s) under partial status: {null_fields}")
        else:
            errors.append(f"Required output_contract field(s) are null: {null_fields}")

    for rec_key in ("sources", "uncertainty", "change_records"):
        if rec_key not in result_data or not result_data[rec_key]:
            warnings.append(f"Recommended provenance field '{rec_key}' is missing or empty.")

    ref_paths: List[str] = []
    collect_referenced_paths(result_data, output_dir, ref_paths)
    missing_artifacts: List[str] = []
    for rp in sorted(set(ref_paths)):
        if rp.startswith(("http://", "https://", "sqlite://")):
            continue
        p = Path(rp)
        candidate = p if p.is_absolute() else (output_dir / p)
        if not candidate.exists():
            missing_artifacts.append(rp)
    if missing_artifacts:
        warnings.append(f"Referenced file path(s) not found on disk: {missing_artifacts[:10]}")

    reconciliation = reconcile_report_and_metrics(report_path, result_data, metrics)
    warnings.extend(f"{w['issue']} at {w['location']}" for w in reconciliation["warnings"])
    if not reconciliation["passed"]:
        errors.append(
            f"Numeric/coverage reconciliation failed with {reconciliation['mismatch_count']} issue(s) "
            f"(coverage_status={reconciliation['coverage_status']})."
        )

    raw_verification = None
    if raw_verify_spec is not None:
        raw_verification = independent_raw_verification(raw_verify_spec, metrics)
        warnings.extend(f"{w['issue']} at {w['location']}" for w in raw_verification["warnings"])
        if not raw_verification["passed"]:
            errors.append(
                f"Independent raw-record verification failed with {raw_verification['mismatch_count']} issue(s)."
            )

    return {
        "schema_version": SCHEMA_VERSION,
        "validated_at_utc": utc_now_iso(),
        "passed": len(errors) == 0,
        "result_path": str(result_path.resolve()),
        "case_id": actual_case_id,
        "expected_case_id": expected_case_id,
        "required_fields_checked": required_fields,
        "metric_collisions": metric_collisions or [],
        "errors": errors,
        "warnings": warnings,
        "reconciliation": reconciliation,
        "independent_raw_verification": raw_verification,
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
    parser = argparse.ArgumentParser(description="Stage 4: Namespaced SSOT report backfill, reconciliation, and contract validation.")
    parser.add_argument("--metrics-json", type=str, action="append", default=[], help="JSON file(s) containing a flat `metrics` dict (optionally `namespace=path`).")
    parser.add_argument("--report-template", type=Path, default=None, help="Markdown template with {{metric_id}} placeholders.")
    parser.add_argument("--report-out", type=Path, default=None, help="Output path for rendered report.md.")
    parser.add_argument("--reconcile-report", type=Path, default=None, help="Existing report.md to check for numeric drift and visible coverage.")
    parser.add_argument("--result-json", type=Path, default=None, help="Path to /app/output/result.json to validate.")
    parser.add_argument("--case-json", type=Path, default=None, help="Path to /input/case.json with output_contract.")
    parser.add_argument("--raw-verify-spec", type=Path, default=None, help="Optional JSON spec for independent raw CSV/SQLite verification.")
    parser.add_argument("--output-dir", type=Path, default=Path("/app/output"), help="Output directory for validation & manifest files.")
    parser.add_argument("--commands-json", type=Path, default=None, help="JSON list of shell commands to emit into reproduce.sh.")
    parser.add_argument("--raw-snapshots", type=Path, default=None, help="Optional raw_snapshots.json to embed checksums in reproduce.sh.")
    parser.add_argument("--reproduce-out", type=Path, default=None, help="Output path for reproduce.sh.")
    args = parser.parse_args()

    ensure_dir(args.output_dir)
    try:
        return run(args)
    except (InvalidJSON, json.JSONDecodeError, UnicodeError) as exc:
        failure = {"passed": False, "errors": [f"Strict JSON parse failed: {exc}"], "warnings": []}
        write_json(args.output_dir / "validation_report.json", failure)
        print(json.dumps(failure, ensure_ascii=False))
        return 2


def run(args: argparse.Namespace) -> int:
    metrics, metric_sources, source_files, collisions = load_merged_metrics_with_collisions(args.metrics_json)
    summary: Dict[str, Any] = {
        "status": "ok" if not collisions else "collision_warning",
        "metrics_loaded": len(metrics),
        "metric_collisions": collisions,
    }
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

    raw_spec = None
    if args.raw_verify_spec:
        raw_spec = read_json(args.raw_verify_spec) if args.raw_verify_spec.exists() else {"verifications": []}

    target_report = args.reconcile_report or args.report_out
    if args.result_json:
        val = validate_result_contract(
            args.result_json,
            args.case_json,
            args.output_dir,
            metrics,
            target_report,
            metric_collisions=collisions,
            raw_verify_spec=raw_spec,
        )
        write_json(args.output_dir / "validation_report.json", val)
        summary["validation_passed"] = val["passed"]
        summary["validation_errors"] = val["errors"]
        summary["validation_warnings"] = val["warnings"]
        if not val["passed"]:
            exit_code = 2
    elif target_report and target_report.exists():
        rec = reconcile_report_and_metrics(target_report, None, metrics)
        if raw_spec is not None:
            raw = independent_raw_verification(raw_spec, metrics)
            rec["independent_raw_verification"] = raw
            rec["warnings"].extend(raw["warnings"])
            rec["passed"] = rec["passed"] and raw["passed"]
        if collisions:
            rec["warnings"].append({"location": "metrics_merge", "issue": "metric_collision", "collisions": collisions})
        summary["reconciliation_warnings"] = rec["warnings"]
        write_json(args.output_dir / "reconciliation_report.json", rec)
        summary["reconciliation_passed"] = rec["passed"]
        summary["reconciliation_mismatches"] = rec["mismatches"]
        if not rec["passed"]:
            exit_code = 2

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
