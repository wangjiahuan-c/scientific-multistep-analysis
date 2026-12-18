#!/usr/bin/env python3
"""Stage 1: Declarative, rule-prioritized schema alignment and auditable data cleaning engine.

Design principles:
- Never silently drop rows, coerce invalid strings, or delete outliers.
- Execute explicit rules in fixed priority order and record before/after row counts,
  summary distribution shifts, exact affected row indices, and SHA-256 snapshots.
- Default policy for duplicates, missing values, and outliers is `flag_only` unless
  explicitly configured in cleaning_rules.json, preserving sensitivity masks for Stage 2.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    ensure_dir,
    is_missing_token,
    load_tabular_dataframe,
    looks_numeric_token,
    make_anomaly,
    read_json,
    sanitize_identifier,
    sha256_file,
    utc_now_iso,
    write_json,
)


def summarize_numeric_series(s: Any) -> Dict[str, Optional[float]]:
    import numpy as np
    import pandas as pd

    num = pd.to_numeric(s, errors="coerce").dropna()
    if len(num) == 0:
        return {"n": 0, "mean": None, "sd": None, "median": None, "q1": None, "q3": None, "min": None, "max": None}
    arr = num.to_numpy(dtype=float)
    q1, med, q3 = np.percentile(arr, [25, 50, 75])
    return {
        "n": int(len(arr)),
        "mean": round(float(np.mean(arr)), 6),
        "sd": round(float(np.std(arr, ddof=1)), 6) if len(arr) > 1 else 0.0,
        "median": round(float(med), 6),
        "q1": round(float(q1), 6),
        "q3": round(float(q3), 6),
        "min": round(float(np.min(arr)), 6),
        "max": round(float(np.max(arr)), 6),
    }


def detect_outliers_mask(series: Any, method: str = "iqr", threshold: Optional[float] = None) -> Tuple[List[bool], Dict[str, Any]]:
    import numpy as np
    import pandas as pd

    num = pd.to_numeric(series, errors="coerce")
    valid = num.dropna().to_numpy(dtype=float)
    n_valid = len(valid)
    mask = [False] * len(series)
    meta: Dict[str, Any] = {"method": method, "n_valid": n_valid, "bounds": None}

    if n_valid < 4:
        meta["note"] = "Too few valid values (<4) for outlier detection"
        return mask, meta

    if method == "iqr":
        k = float(threshold if threshold is not None else 1.5)
        q1, q3 = np.percentile(valid, [25, 75])
        iqr = float(q3 - q1)
        if iqr == 0.0:
            meta["note"] = "IQR is 0; no IQR outliers flagged"
            meta["bounds"] = {"q1": float(q1), "q3": float(q3), "iqr": 0.0, "k": k}
            return mask, meta
        low, high = float(q1 - k * iqr), float(q3 + k * iqr)
        meta["bounds"] = {"low": round(low, 6), "high": round(high, 6), "q1": round(float(q1), 6), "q3": round(float(q3), 6), "iqr": round(iqr, 6), "k": k}
        for i, val in enumerate(num.tolist()):
            if val is not None and not (isinstance(val, float) and math.isnan(val)):
                if val < low or val > high:
                    mask[i] = True
        return mask, meta

    if method == "mad":
        k = float(threshold if threshold is not None else 3.5)
        med = float(np.median(valid))
        mad = float(np.median(np.abs(valid - med)))
        if mad == 0.0:
            meta["note"] = "MAD is 0; no MAD outliers flagged"
            meta["bounds"] = {"median": round(med, 6), "mad": 0.0, "k": k}
            return mask, meta
        meta["bounds"] = {"median": round(med, 6), "mad": round(mad, 6), "threshold_mod_z": k}
        for i, val in enumerate(num.tolist()):
            if val is not None and not (isinstance(val, float) and math.isnan(val)):
                mod_z = 0.6745 * abs(val - med) / mad
                if mod_z > k:
                    mask[i] = True
        return mask, meta

    if method == "zscore":
        k = float(threshold if threshold is not None else 3.0)
        mu = float(np.mean(valid))
        sd = float(np.std(valid, ddof=1))
        if sd == 0.0:
            meta["note"] = "SD is 0; no z-score outliers flagged"
            meta["bounds"] = {"mean": round(mu, 6), "sd": 0.0, "k": k}
            return mask, meta
        low, high = mu - k * sd, mu + k * sd
        meta["bounds"] = {"low": round(low, 6), "high": round(high, 6), "mean": round(mu, 6), "sd": round(sd, 6), "k": k}
        for i, val in enumerate(num.tolist()):
            if val is not None and not (isinstance(val, float) and math.isnan(val)):
                if abs((val - mu) / sd) > k:
                    mask[i] = True
        return mask, meta

    raise ValueError(f"Unsupported outlier_method: {method}")


def main() -> int:
    import numpy as np
    import pandas as pd

    parser = argparse.ArgumentParser(description="Stage 1: Declarative schema alignment & auditable cleaning.")
    parser.add_argument("--input", type=Path, required=True, help="Raw tabular input file (CSV/TSV/JSON/Excel).")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for cleaned CSV and audit logs.")
    parser.add_argument("--rules", type=Path, default=None, help='Optional cleaning_rules.json (default: flag_only). Add "missing_codes": [-999, "ND"] for extra missing tokens across all columns. Zero is valid by default.')
    parser.add_argument("--delimiter", type=str, default=None, help="Optional explicit CSV delimiter.")
    parser.add_argument("--add-audit-columns", action="store_true", help="Append _raw_row_id, _is_exact_dup, _is_outlier_any to cleaned CSV.")
    args = parser.parse_args()

    ensure_dir(args.out_dir)
    anomalies: List[Dict[str, Any]] = []
    step_logs: List[Dict[str, Any]] = []

    rules: Dict[str, Any] = {}
    if args.rules is not None:
        rules = read_json(args.rules)

    if not args.input.exists():
        anomalies.append(
            make_anomaly(
                category="missing_input_file",
                severity="error",
                source=str(args.input),
                message=f"Input file does not exist: {args.input}",
                action_taken="recorded_error",
                needs_human_review=True,
            )
        )
        write_json(args.out_dir / "cleaning_audit_log.json", {"schema_version": SCHEMA_VERSION, "status": "error", "anomalies": anomalies})
        return 1

    raw_df, raw_meta = load_tabular_dataframe(args.input, delimiter=args.delimiter)
    raw_rows, raw_cols = raw_df.shape

    if raw_rows == 0:
        anomalies.append(
            make_anomaly(
                category="empty_table",
                severity="error",
                source=str(args.input),
                message="Input table has 0 rows; cleaning aborted cleanly with empty output.",
                action_taken="aborted_cleanly",
                needs_human_review=True,
            )
        )
        cleaned_path = args.out_dir / "cleaned_data.csv"
        raw_df.to_csv(cleaned_path, index=False, encoding="utf-8")
        write_json(
            args.out_dir / "cleaning_audit_log.json",
            {
                "schema_version": SCHEMA_VERSION,
                "status": "empty_input",
                "raw_snapshot": raw_meta,
                "raw_shape": {"rows": 0, "columns": raw_cols},
                "cleaned_shape": {"rows": 0, "columns": raw_cols},
                "steps": [],
                "anomalies": anomalies,
                "metrics": {"clean.raw_rows": 0, "clean.final_rows": 0, "clean.rows_dropped": 0},
            },
        )
        write_json(args.out_dir / "anomaly_register.json", {"schema_version": SCHEMA_VERSION, "anomalies": anomalies})
        return 0

    df = raw_df.copy()
    # Preserve immutable raw row index (0-based data row index) for provenance
    df["_raw_row_id"] = list(range(len(df)))

    # ------------------------------------------------------------------
    # Step 1: Schema alignment & column harmonization
    # ------------------------------------------------------------------
    normalize_names = bool(rules.get("normalize_column_names", False))
    rename_map_cfg: Dict[str, str] = dict(rules.get("column_rename", {}))
    strip_col_ws = bool(rules.get("strip_column_whitespace", True))

    schema_mapping: List[Dict[str, Any]] = []
    new_columns: List[str] = []
    seen_names: Dict[str, int] = {}

    for raw_c in list(raw_df.columns):
        target = str(raw_c)
        if strip_col_ws:
            target = target.strip()
        if str(raw_c) in rename_map_cfg:
            target = rename_map_cfg[str(raw_c)]
        elif target in rename_map_cfg:
            target = rename_map_cfg[target]
        elif normalize_names:
            target = sanitize_identifier(target)

        # Ensure unique column names
        if target in seen_names:
            seen_names[target] += 1
            dedup_target = f"{target}_{seen_names[target]}"
            anomalies.append(
                make_anomaly(
                    category="duplicate_column_name",
                    severity="warning",
                    source=str(args.input.name),
                    column=str(raw_c),
                    message=f"Duplicate target column name '{target}' disambiguated to '{dedup_target}'.",
                    action_taken="renamed",
                )
            )
            target = dedup_target
        else:
            seen_names[target] = 1

        new_columns.append(target)
        schema_mapping.append(
            {
                "raw_column": str(raw_c),
                "cleaned_column": target,
                "renamed": str(raw_c) != target,
                "unit_before": rules.get("column_units", {}).get(target),
                "unit_after": rules.get("column_units", {}).get(target),
                "declared_type": None,
                "coercion_failures": 0,
            }
        )

    df.columns = new_columns + ["_raw_row_id"]

    # Check required columns if declared
    required_cols = list(rules.get("required_columns", []))
    missing_req = [c for c in required_cols if c not in new_columns]
    if missing_req:
        anomalies.append(
            make_anomaly(
                category="missing_required_columns",
                severity="error",
                source=str(args.input.name),
                message=f"Required columns missing after schema alignment: {missing_req}.",
                action_taken="flagged_only",
                needs_human_review=True,
                details={"missing_columns": missing_req, "available_columns": new_columns},
            )
        )

    step_logs.append(
        {
            "step": "1_schema_alignment",
            "rows_before": len(df),
            "rows_after": len(df),
            "renamed_columns": [m for m in schema_mapping if m["renamed"]],
            "missing_required_columns": missing_req,
        }
    )

    # Trim string whitespace and standardize missing tokens to pd.NA
    codes = rules.get("missing_codes", [])
    missing_codes = {str(code).strip() for code in codes} if isinstance(codes, list) else set()
    data_cols = [c for c in df.columns if c != "_raw_row_id"]
    missing_counts_raw: Dict[str, int] = {}
    for c in data_cols:
        cleaned_vals = []
        miss_cnt = 0
        for v in df[c].tolist():
            if is_missing_token(v) or (missing_codes and str(v).strip() in missing_codes):
                cleaned_vals.append(np.nan)
                miss_cnt += 1
            else:
                cleaned_vals.append(str(v).strip() if isinstance(v, str) else v)
        df[c] = cleaned_vals
        missing_counts_raw[c] = miss_cnt

    # ------------------------------------------------------------------
    # Step 2: Explicit type coercion & unit conversion
    # ------------------------------------------------------------------
    numeric_cols_cfg = rules.get("numeric_columns")
    categorical_cols_cfg = set(rules.get("categorical_columns", []))
    if numeric_cols_cfg is None:
        # Infer numeric columns (>= 80% of non-missing values look numeric)
        inferred_numeric: List[str] = []
        for c in data_cols:
            if c in categorical_cols_cfg:
                continue
            non_null = [v for v in df[c].tolist() if not is_missing_token(v)]
            if non_null:
                ratio = sum(1 for v in non_null if looks_numeric_token(v)) / len(non_null)
                if ratio >= 0.8:
                    inferred_numeric.append(c)
        numeric_cols = inferred_numeric
    else:
        numeric_cols = [c for c in numeric_cols_cfg if c in data_cols]

    coercion_report: Dict[str, Any] = {}
    numeric_dist_before: Dict[str, Any] = {}
    schema_by_clean = {m["cleaned_column"]: m for m in schema_mapping}

    for c in data_cols:
        if c in numeric_cols:
            schema_by_clean[c]["declared_type"] = "numeric"
            failed_rows: List[int] = []
            failed_samples: List[Dict[str, Any]] = []
            coerced_vals: List[Any] = []
            for row_id, raw_v in zip(df["_raw_row_id"].tolist(), df[c].tolist()):
                if is_missing_token(raw_v):
                    coerced_vals.append(np.nan)
                else:
                    s_val = str(raw_v).strip().replace(",", "")
                    try:
                        fval = float(s_val)
                        if math.isfinite(fval):
                            coerced_vals.append(fval)
                        else:
                            raise ValueError("non-finite")
                    except ValueError:
                        coerced_vals.append(np.nan)
                        failed_rows.append(int(row_id))
                        if len(failed_samples) < 10:
                            failed_samples.append({"raw_row_id": int(row_id), "raw_value": str(raw_v)})
            df[c] = pd.Series(coerced_vals, index=df.index, dtype="float64")
            schema_by_clean[c]["coercion_failures"] = len(failed_rows)
            if failed_rows:
                coercion_report[c] = {"failed_count": len(failed_rows), "samples": failed_samples}
                anomalies.append(
                    make_anomaly(
                        category="type_coercion_failure",
                        severity="warning",
                        source=str(args.input.name),
                        column=c,
                        message=(
                            f"Column '{c}' had {len(failed_rows)} non-numeric value(s) coerced to missing (NaN); "
                            f"samples: {failed_samples[:5]}."
                        ),
                        affected_rows=failed_rows,
                        action_taken="coerced_to_missing_and_logged",
                        needs_human_review=True,
                    )
                )
            numeric_dist_before[c] = summarize_numeric_series(df[c])
        else:
            schema_by_clean[c]["declared_type"] = "categorical_or_text"

    # Optional unit conversions
    unit_conv_cfg: Dict[str, Any] = dict(rules.get("unit_conversions", {}))
    applied_unit_convs: List[Dict[str, Any]] = []
    for col, conv in unit_conv_cfg.items():
        if col not in df.columns or col not in numeric_cols:
            anomalies.append(
                make_anomaly(
                    category="unit_conversion_skipped",
                    severity="warning",
                    source=str(args.input.name),
                    column=col,
                    message=f"Unit conversion requested for '{col}', but column is missing or non-numeric.",
                    action_taken="skipped",
                )
            )
            continue
        factor = float(conv.get("factor", 1.0))
        offset = float(conv.get("offset", 0.0))
        df[col] = df[col] * factor + offset
        schema_by_clean[col]["unit_before"] = conv.get("from_unit")
        schema_by_clean[col]["unit_after"] = conv.get("to_unit")
        applied_unit_convs.append({"column": col, "factor": factor, "offset": offset, "from_unit": conv.get("from_unit"), "to_unit": conv.get("to_unit")})

    step_logs.append(
        {
            "step": "2_type_coercion_and_units",
            "rows_before": len(df),
            "rows_after": len(df),
            "numeric_columns": numeric_cols,
            "coercion_failures": coercion_report,
            "unit_conversions": applied_unit_convs,
        }
    )

    # ------------------------------------------------------------------
    # Step 3: Duplicate detection & policy
    # ------------------------------------------------------------------
    dup_policy = str(rules.get("duplicate_policy", "flag_only")).lower()
    key_cols = [c for c in rules.get("key_columns", []) if c in data_cols]
    subset_cols = key_cols if (key_cols and "key" in dup_policy) else data_cols

    exact_dup_all_mask = df.duplicated(subset=data_cols, keep=False)
    exact_dup_extra_mask = df.duplicated(subset=data_cols, keep="first")
    policy_dup_mask = df.duplicated(subset=subset_cols, keep="last" if "keep_last" in dup_policy else "first")

    rows_before_dup = len(df)
    dup_dropped_ids: List[int] = []
    if dup_policy in ("drop_exact_keep_first", "drop_exact_keep_last", "drop_key_keep_first", "drop_key_keep_last"):
        keep_opt = "last" if "keep_last" in dup_policy else "first"
        drop_mask = df.duplicated(subset=subset_cols, keep=keep_opt)
        dup_dropped_ids = [int(x) for x in df.loc[drop_mask, "_raw_row_id"].tolist()]
        df = df.loc[~drop_mask].copy()
        if dup_dropped_ids:
            anomalies.append(
                make_anomaly(
                    category="duplicates_removed_by_rule",
                    severity="info",
                    source=str(args.input.name),
                    message=f"Removed {len(dup_dropped_ids)} duplicate row(s) under policy '{dup_policy}' on {subset_cols}.",
                    affected_rows=dup_dropped_ids,
                    action_taken=dup_policy,
                )
            )
    else:
        n_extra = int(exact_dup_extra_mask.sum())
        if n_extra > 0:
            anomalies.append(
                make_anomaly(
                    category="exact_duplicate_rows_retained",
                    severity="warning",
                    source=str(args.input.name),
                    message=(
                        f"Retained {n_extra} extra exact duplicate row(s) ({int(exact_dup_all_mask.sum())} involved) "
                        f"under default '{dup_policy}' policy; sensitivity mask recorded."
                    ),
                    affected_rows=[int(x) for x in df.loc[exact_dup_all_mask, "_raw_row_id"].tolist()],
                    action_taken="flagged_only",
                )
            )

    step_logs.append(
        {
            "step": "3_duplicate_handling",
            "policy": dup_policy,
            "subset_columns": subset_cols,
            "rows_before": rows_before_dup,
            "rows_after": len(df),
            "rows_dropped": rows_before_dup - len(df),
            "dropped_raw_row_ids": dup_dropped_ids[:50],
        }
    )

    # ------------------------------------------------------------------
    # Step 4: Missing-value handling (explicit per-column or global rule)
    # ------------------------------------------------------------------
    missing_cfg = rules.get("missing_policy", "flag_only")
    default_missing_policy = missing_cfg if isinstance(missing_cfg, str) else str(missing_cfg.get("default", "flag_only"))
    per_col_missing: Dict[str, Any] = missing_cfg.get("columns", {}) if isinstance(missing_cfg, dict) else {}

    rows_before_miss = len(df)
    missing_actions: List[Dict[str, Any]] = []
    drop_row_mask = pd.Series(False, index=df.index)

    for c in data_cols:
        col_miss_mask = df[c].isna()
        n_miss = int(col_miss_mask.sum())
        if n_miss == 0:
            continue
        col_rule = per_col_missing.get(c, default_missing_policy)
        policy_name = col_rule if isinstance(col_rule, str) else str(col_rule.get("strategy", default_missing_policy))
        miss_row_ids = [int(x) for x in df.loc[col_miss_mask, "_raw_row_id"].tolist()]

        if policy_name == "drop_row":
            drop_row_mask = drop_row_mask | col_miss_mask
            missing_actions.append({"column": c, "policy": "drop_row", "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
        elif policy_name == "impute_median" and c in numeric_cols:
            val = float(df[c].median()) if df[c].notna().any() else None
            if val is not None:
                df.loc[col_miss_mask, c] = val
                missing_actions.append({"column": c, "policy": "impute_median", "fill_value": round(val, 6), "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
        elif policy_name == "impute_mean" and c in numeric_cols:
            val = float(df[c].mean()) if df[c].notna().any() else None
            if val is not None:
                df.loc[col_miss_mask, c] = val
                missing_actions.append({"column": c, "policy": "impute_mean", "fill_value": round(val, 6), "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
        elif policy_name == "impute_group_median" and c in numeric_cols and isinstance(col_rule, dict) and col_rule.get("group_by") in data_cols:
            grp_col = col_rule["group_by"]
            group_medians = df.groupby(grp_col, dropna=False)[c].median().to_dict()
            global_med = float(df[c].median()) if df[c].notna().any() else np.nan
            for idx in df.index[col_miss_mask]:
                g = df.at[idx, grp_col]
                fill = group_medians.get(g, global_med)
                df.at[idx, c] = global_med if (fill is None or (isinstance(fill, float) and math.isnan(fill))) else fill
            missing_actions.append({"column": c, "policy": "impute_group_median", "group_by": grp_col, "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
        elif policy_name == "impute_mode":
            modes = df[c].dropna().mode()
            if len(modes) > 0:
                fill_val = modes.iloc[0]
                df.loc[col_miss_mask, c] = fill_val
                missing_actions.append({"column": c, "policy": "impute_mode", "fill_value": fill_val, "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
        elif policy_name == "impute_constant" and isinstance(col_rule, dict) and "value" in col_rule:
            fill_val = col_rule["value"]
            df.loc[col_miss_mask, c] = fill_val
            missing_actions.append({"column": c, "policy": "impute_constant", "fill_value": fill_val, "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
        else:
            missing_actions.append({"column": c, "policy": "flag_only", "affected_count": n_miss, "raw_row_ids": miss_row_ids[:30]})
            anomalies.append(
                make_anomaly(
                    category="missing_values_retained",
                    severity="warning",
                    source=str(args.input.name),
                    column=c,
                    message=f"Retained {n_miss} missing value(s) in '{c}' under '{policy_name}' policy.",
                    affected_rows=miss_row_ids,
                    action_taken="flagged_only",
                )
            )

    dropped_missing_ids: List[int] = []
    if drop_row_mask.any():
        dropped_missing_ids = [int(x) for x in df.loc[drop_row_mask, "_raw_row_id"].tolist()]
        df = df.loc[~drop_row_mask].copy()
        anomalies.append(
            make_anomaly(
                category="rows_dropped_missing_by_rule",
                severity="info",
                source=str(args.input.name),
                message=f"Dropped {len(dropped_missing_ids)} row(s) containing missing values per explicit drop_row policy.",
                affected_rows=dropped_missing_ids,
                action_taken="drop_row",
            )
        )

    step_logs.append(
        {
            "step": "4_missing_value_handling",
            "rows_before": rows_before_miss,
            "rows_after": len(df),
            "rows_dropped": rows_before_miss - len(df),
            "actions": missing_actions,
            "dropped_raw_row_ids": dropped_missing_ids[:50],
        }
    )

    # ------------------------------------------------------------------
    # Step 5: Domain range checks & outlier auditing
    # ------------------------------------------------------------------
    domain_checks: Dict[str, Any] = dict(rules.get("domain_checks", {}))
    domain_violations: List[Dict[str, Any]] = []
    for col, spec in domain_checks.items():
        if col not in df.columns:
            continue
        viol_ids: List[int] = []
        if col in numeric_cols:
            s = pd.to_numeric(df[col], errors="coerce")
            if "min" in spec and spec["min"] is not None:
                viol_ids.extend([int(x) for x in df.loc[s < float(spec["min"]), "_raw_row_id"].tolist()])
            if "max" in spec and spec["max"] is not None:
                viol_ids.extend([int(x) for x in df.loc[s > float(spec["max"]), "_raw_row_id"].tolist()])
        if "allowed_values" in spec and isinstance(spec["allowed_values"], list):
            allowed = set(str(x) for x in spec["allowed_values"])
            bad = df[col].dropna().astype(str).apply(lambda v: v not in allowed)
            viol_ids.extend([int(x) for x in df.loc[bad.reindex(df.index, fill_value=False), "_raw_row_id"].tolist()])
        viol_ids = sorted(set(viol_ids))
        if viol_ids:
            domain_violations.append({"column": col, "spec": spec, "count": len(viol_ids), "raw_row_ids": viol_ids[:30]})
            anomalies.append(
                make_anomaly(
                    category="domain_constraint_violation",
                    severity="warning",
                    source=str(args.input.name),
                    column=col,
                    message=f"Column '{col}' has {len(viol_ids)} value(s) violating domain constraints {spec}.",
                    affected_rows=viol_ids,
                    action_taken="flagged_only",
                    needs_human_review=True,
                )
            )

    outlier_method = str(rules.get("outlier_method", "iqr")).lower()
    outlier_threshold = rules.get("outlier_threshold", None)
    outlier_action = str(rules.get("outlier_action", "flag_only")).lower()
    outlier_cols = [c for c in rules.get("outlier_columns", numeric_cols) if c in numeric_cols]

    outlier_summary: Dict[str, Any] = {}
    any_outlier_mask = [False] * len(df)
    raw_ids_now = df["_raw_row_id"].tolist()

    for col in outlier_cols:
        mask, meta = detect_outliers_mask(df[col], method=outlier_method, threshold=outlier_threshold)
        flagged_raw_ids = [int(raw_ids_now[i]) for i, is_out in enumerate(mask) if is_out]
        outlier_summary[col] = {
            "count": len(flagged_raw_ids),
            "method": outlier_method,
            "bounds": meta.get("bounds"),
            "note": meta.get("note"),
            "sample_raw_row_ids": flagged_raw_ids[:20],
        }
        if flagged_raw_ids:
            for i, is_out in enumerate(mask):
                if is_out:
                    any_outlier_mask[i] = True
            anomalies.append(
                make_anomaly(
                    category="statistical_outlier",
                    severity="info",
                    source=str(args.input.name),
                    column=col,
                    message=f"Detected {len(flagged_raw_ids)} outlier(s) in '{col}' using {outlier_method} ({meta.get('bounds')}).",
                    affected_rows=flagged_raw_ids,
                    action_taken=outlier_action,
                )
            )
            if outlier_action == "winsorize" and meta.get("bounds") and "low" in meta["bounds"] and "high" in meta["bounds"]:
                df[col] = df[col].clip(lower=meta["bounds"]["low"], upper=meta["bounds"]["high"])

    rows_before_out = len(df)
    outlier_dropped_ids: List[int] = []
    if outlier_action == "drop_row" and any(any_outlier_mask):
        keep_ser = pd.Series([not x for x in any_outlier_mask], index=df.index)
        outlier_dropped_ids = [int(x) for x in df.loc[~keep_ser, "_raw_row_id"].tolist()]
        df = df.loc[keep_ser].copy()
        any_outlier_mask = [False] * len(df)

    step_logs.append(
        {
            "step": "5_domain_and_outlier_audit",
            "outlier_method": outlier_method,
            "outlier_action": outlier_action,
            "rows_before": rows_before_out,
            "rows_after": len(df),
            "rows_dropped": rows_before_out - len(df),
            "total_rows_with_any_outlier_flag": sum(1 for x in any_outlier_mask if x),
            "domain_violations": domain_violations,
            "outliers_by_column": outlier_summary,
            "dropped_raw_row_ids": outlier_dropped_ids[:50],
        }
    )

    # Final post-cleaning distributions
    numeric_dist_after = {c: summarize_numeric_series(df[c]) for c in numeric_cols}
    dist_comparison = {
        c: {"before": numeric_dist_before.get(c), "after": numeric_dist_after.get(c)}
        for c in numeric_cols
    }

    # Sensitivity masks on final dataframe (0-based row indices in cleaned_data.csv)
    final_exact_dup_mask = df.duplicated(subset=data_cols, keep="first").tolist()
    sensitivity_masks = {
        "n_rows": len(df),
        "raw_row_ids": [int(x) for x in df["_raw_row_id"].tolist()],
        "is_exact_duplicate_extra": [bool(x) for x in final_exact_dup_mask],
        "is_outlier_any": [bool(x) for x in any_outlier_mask],
        "n_exact_duplicate_extra": sum(1 for x in final_exact_dup_mask if x),
        "n_outlier_any": sum(1 for x in any_outlier_mask if x),
    }

    # Export cleaned CSV
    cleaned_path = args.out_dir / "cleaned_data.csv"
    out_df = df[data_cols].copy()
    if args.add_audit_columns:
        out_df["_raw_row_id"] = df["_raw_row_id"].values
        out_df["_is_exact_dup"] = final_exact_dup_mask
        out_df["_is_outlier_any"] = any_outlier_mask
    out_df.to_csv(cleaned_path, index=False, encoding="utf-8")
    cleaned_sha = sha256_file(cleaned_path)

    # Flat Metric-ID registry for SSOT report backfill
    metrics: Dict[str, Any] = {
        "clean.raw_rows": raw_rows,
        "clean.raw_columns": raw_cols,
        "clean.final_rows": len(out_df),
        "clean.final_columns": len(data_cols),
        "clean.rows_dropped_total": raw_rows - len(out_df),
        "clean.row_retention_pct": round(100.0 * len(out_df) / raw_rows, 4) if raw_rows else 0.0,
        "clean.duplicates_dropped": len(dup_dropped_ids),
        "clean.duplicates_flagged_remaining": sensitivity_masks["n_exact_duplicate_extra"],
        "clean.missing_rows_dropped": len(dropped_missing_ids),
        "clean.outliers_flagged_rows": sensitivity_masks["n_outlier_any"],
        "clean.outliers_dropped": len(outlier_dropped_ids),
        "clean.coercion_failure_columns": len(coercion_report),
        "clean.anomaly_count": len(anomalies),
    }

    audit_payload = {
        "schema_version": SCHEMA_VERSION,
        "stage": "stage_1_cleaning_and_audit",
        "generated_at_utc": utc_now_iso(),
        "status": "ok",
        "raw_snapshot": raw_meta,
        "cleaned_output": {
            "path": str(cleaned_path.resolve()),
            "sha256": cleaned_sha,
            "rows": len(out_df),
            "columns": list(out_df.columns),
        },
        "rules_applied": rules or {"mode": "default_safe_flag_only"},
        "steps": step_logs,
        "distribution_before_after": dist_comparison,
        "sensitivity_masks_summary": {
            "n_rows": sensitivity_masks["n_rows"],
            "n_exact_duplicate_extra": sensitivity_masks["n_exact_duplicate_extra"],
            "n_outlier_any": sensitivity_masks["n_outlier_any"],
        },
        "metrics": metrics,
        "anomalies_count": len(anomalies),
    }

    write_json(args.out_dir / "cleaning_audit_log.json", audit_payload)
    write_json(args.out_dir / "schema_mapping.json", {"schema_version": SCHEMA_VERSION, "columns": schema_mapping})
    write_json(args.out_dir / "sensitivity_masks.json", sensitivity_masks)
    write_json(args.out_dir / "anomaly_register.json", {"schema_version": SCHEMA_VERSION, "anomalies": anomalies})

    print(
        json.dumps(
            {
                "status": "ok",
                "raw_rows": raw_rows,
                "final_rows": len(out_df),
                "rows_dropped": raw_rows - len(out_df),
                "anomalies": len(anomalies),
                "cleaned_csv": str(cleaned_path),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
