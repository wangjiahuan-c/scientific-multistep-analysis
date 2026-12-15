#!/usr/bin/env python3
"""Stage 0: Intake discovery, input snapshotting, schema profiling, and early checkpointing.

Inspects /input (or --input-dir) to discover case.json, task.md, data dictionaries,
tabular files (CSV/TSV/JSON/Excel/Parquet), SQLite databases, and PDFs/docs.
Computes SHA-256 hashes of every raw input, profiles data quality risks without
mutating raw files, extracts output_contract fields, and saves an initial honest
checkpoint under --output-dir/result.json (unless --no-checkpoint is set).
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    collect_environment_info,
    detect_encoding_and_read_text,
    ensure_dir,
    extract_contract_fields,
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

TABULAR_EXTS = {".csv", ".tsv", ".txt", ".data", ".xlsx", ".xls", ".parquet"}
SQLITE_EXTS = {".db", ".sqlite", ".sqlite3"}
DOC_EXTS = {".md", ".pdf", ".yaml", ".yml", ".sql"}


def profile_tabular(path: Path, anomalies: List[Dict[str, Any]]) -> Dict[str, Any]:
    import pandas as pd

    try:
        df, meta = load_tabular_dataframe(path)
    except Exception as exc:
        anomalies.append(
            make_anomaly(
                category="intake_read_failure",
                severity="error",
                source=str(path),
                message=f"Failed to read tabular file: {type(exc).__name__}: {exc}",
                action_taken="recorded_error",
                needs_human_review=True,
            )
        )
        return {"path": str(path), "status": "read_error", "error": str(exc)}

    n_rows, n_cols = df.shape
    if n_rows == 0:
        anomalies.append(
            make_anomaly(
                category="empty_table",
                severity="error",
                source=str(path),
                message="Tabular file contains 0 data rows.",
                action_taken="flagged_only",
                needs_human_review=True,
            )
        )

    if meta.get("possible_headerless"):
        anomalies.append(
            make_anomaly(
                category="possible_headerless_csv",
                severity="warning",
                source=str(path),
                message="All column headers appear numeric; verify whether the CSV has a header row.",
                action_taken="flagged_only",
                needs_human_review=True,
            )
        )

    # Detect duplicate column names or whitespace-padded column names
    raw_cols = list(df.columns)
    sanitized_cols = [sanitize_identifier(c) for c in raw_cols]
    col_profiles: List[Dict[str, Any]] = []

    for idx, col in enumerate(raw_cols):
        series = df.iloc[:, idx]
        stripped_name = str(col).strip()
        if stripped_name != str(col):
            anomalies.append(
                make_anomaly(
                    category="column_name_whitespace",
                    severity="warning",
                    source=str(path),
                    column=str(col),
                    message=f"Column name has leading/trailing whitespace: {col!r}",
                    action_taken="flagged_only",
                )
            )

        vals = series.tolist()
        missing_idx = [i for i, v in enumerate(vals) if is_missing_token(v)]
        non_missing = [v for v in vals if not is_missing_token(v)]
        numeric_ok = [v for v in non_missing if looks_numeric_token(v)]
        non_numeric = [v for v in non_missing if not looks_numeric_token(v)]

        if non_missing and numeric_ok and non_numeric:
            numeric_ratio = len(numeric_ok) / len(non_missing)
            if numeric_ratio >= 0.7:
                inferred_type = "mixed_mostly_numeric"
                bad_rows = [i for i, v in enumerate(vals) if (not is_missing_token(v) and not looks_numeric_token(v))]
                anomalies.append(
                    make_anomaly(
                        category="mixed_type_column",
                        severity="warning",
                        source=str(path),
                        column=str(col),
                        message=(
                            f"Column '{col}' is {numeric_ratio:.1%} numeric with {len(non_numeric)} "
                            f"non-numeric tokens (sample: {non_numeric[:5]})."
                        ),
                        affected_rows=bad_rows,
                        action_taken="flagged_only",
                        needs_human_review=True,
                    )
                )
            else:
                inferred_type = "categorical_or_text"
        elif non_missing and len(numeric_ok) == len(non_missing):
            inferred_type = "numeric"
        elif not non_missing:
            inferred_type = "all_missing"
        else:
            inferred_type = "categorical_or_text"

        if missing_idx:
            anomalies.append(
                make_anomaly(
                    category="missing_values",
                    severity="warning",
                    source=str(path),
                    column=str(col),
                    message=f"Column '{col}' has {len(missing_idx)}/{n_rows} ({len(missing_idx)/max(n_rows,1):.1%}) missing tokens.",
                    affected_rows=missing_idx,
                    action_taken="flagged_only",
                )
            )

        unique_non_missing = len(set(str(v).strip() for v in non_missing))
        if n_rows > 1 and unique_non_missing <= 1:
            anomalies.append(
                make_anomaly(
                    category="constant_or_empty_column",
                    severity="warning",
                    source=str(path),
                    column=str(col),
                    message=f"Column '{col}' has {unique_non_missing} unique non-missing value(s); zero variance.",
                    action_taken="flagged_only",
                )
            )

        col_profiles.append(
            {
                "raw_name": str(col),
                "suggested_name": sanitized_cols[idx],
                "inferred_type": inferred_type,
                "n_missing": len(missing_idx),
                "missing_rate": round(len(missing_idx) / n_rows, 6) if n_rows else 0.0,
                "n_unique_non_missing": unique_non_missing,
                "sample_values": [str(v) for v in non_missing[:5]],
            }
        )

    # Exact duplicate row detection (on raw string representation)
    dup_mask = df.duplicated(keep=False) if n_rows > 0 else pd.Series([], dtype=bool)
    n_dup_rows_involved = int(dup_mask.sum()) if n_rows > 0 else 0
    n_extra_dup_rows = int(df.duplicated(keep="first").sum()) if n_rows > 0 else 0
    dup_indices = [int(i) for i in df.index[dup_mask].tolist()] if n_dup_rows_involved else []
    if n_extra_dup_rows > 0:
        anomalies.append(
            make_anomaly(
                category="exact_duplicate_rows",
                severity="warning",
                source=str(path),
                message=(
                    f"Detected {n_extra_dup_rows} extra exact duplicate row(s) "
                    f"({n_dup_rows_involved} rows involved). Decide keep vs deduplicate explicitly in cleaning rules."
                ),
                affected_rows=dup_indices,
                action_taken="flagged_only",
            )
        )

    return {
        "path": str(path),
        "status": "ok",
        "meta": meta,
        "shape": {"rows": n_rows, "columns": n_cols},
        "exact_duplicate_extra_rows": n_extra_dup_rows,
        "exact_duplicate_involved_rows": n_dup_rows_involved,
        "columns": col_profiles,
    }


def profile_sqlite_quick(path: Path, anomalies: List[Dict[str, Any]]) -> Dict[str, Any]:
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    info: Dict[str, Any] = {
        "path": str(path),
        "sha256": sha256_file(path),
        "file_size_bytes": path.stat().st_size,
        "status": "ok",
        "tables": [],
    }
    try:
        conn = sqlite3.connect(uri, uri=True)
    except Exception as exc:
        anomalies.append(
            make_anomaly(
                category="sqlite_open_failure",
                severity="error",
                source=str(path),
                message=f"Cannot open SQLite DB in read-only mode: {exc}",
                action_taken="recorded_error",
                needs_human_review=True,
            )
        )
        info["status"] = "open_error"
        info["error"] = str(exc)
        return info

    try:
        cur = conn.cursor()
        objs = cur.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        for obj_type, name in objs:
            quoted = '"' + name.replace('"', '""') + '"'
            try:
                cnt = cur.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
                cols = cur.execute(f"PRAGMA table_info({quoted})").fetchall()
                col_list = [
                    {"cid": c[0], "name": c[1], "type": c[2], "notnull": bool(c[3]), "pk": bool(c[5])}
                    for c in cols
                ]
                if cnt == 0:
                    anomalies.append(
                        make_anomaly(
                            category="empty_sqlite_table",
                            severity="warning",
                            source=f"{path}::{name}",
                            message=f"SQLite {obj_type} '{name}' has 0 rows.",
                            action_taken="flagged_only",
                        )
                    )
                info["tables"].append({"type": obj_type, "name": name, "row_count": cnt, "columns": col_list})
            except Exception as exc:
                info["tables"].append({"type": obj_type, "name": name, "error": str(exc)})
    finally:
        conn.close()
    return info


def extract_question_index(case_data: Any, task_text: Optional[str], contract_info: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build a concise per-question workorder index from actual case.json and task.md only."""
    questions: List[Dict[str, Any]] = []
    seen_texts: set[str] = set()

    def _add(qid: str, qtext: str, source: str, extra: Optional[Dict[str, Any]] = None) -> None:
        cleaned = " ".join(str(qtext).strip().split())
        if not cleaned or cleaned.lower() in seen_texts:
            return
        seen_texts.add(cleaned.lower())
        entry: Dict[str, Any] = {
            "question_id": qid,
            "question": cleaned,
            "source": source,
            "sample_unit": (extra or {}).get("sample_unit"),
            "filter": (extra or {}).get("filter"),
            "comparison_direction": (extra or {}).get("comparison_direction"),
            "required_deliverable": (extra or {}).get("required_deliverable"),
            "status": "pending",
        }
        questions.append(entry)

    if isinstance(case_data, dict):
        for key in ("questions", "tasks", "subtasks", "objectives", "research_questions"):
            items = case_data.get(key)
            if isinstance(items, list):
                for idx, item in enumerate(items, start=1):
                    if isinstance(item, str):
                        _add(f"Q{len(questions) + 1}", item, f"case.json.{key}[{idx - 1}]")
                    elif isinstance(item, dict):
                        qid = str(item.get("id") or item.get("question_id") or f"Q{len(questions) + 1}")
                        qtxt = item.get("question") or item.get("prompt") or item.get("description") or item.get("task") or ""
                        _add(qid, str(qtxt), f"case.json.{key}[{idx - 1}]", extra=item)

    if not questions and task_text:
        for line in task_text.splitlines():
            m = re.match(r"^\s*(?:Q?\d+[\.\)、:]|\-|\*)\s+(.+)$", line)
            if m:
                cand = m.group(1).strip()
                if len(cand) >= 8 and any(tok in cand.lower() for tok in ("?", "？", "compare", "compar", "test", "analy", "estimat", "comput", "calculat", "query", "查询", "比较", "检验", "计算", "分析", "评估", "回归", "相关")):
                    _add(f"Q{len(questions) + 1}", cand, "task.md")
                    if len(questions) >= 12:
                        break

    if not questions and contract_info.get("required_fields"):
        _add(
            "Q1",
            f"Deliver required output_contract fields: {', '.join(contract_info['required_fields'])}",
            "case.json.output_contract",
            extra={"required_deliverable": contract_info["required_fields"]},
        )
    return questions


def build_early_checkpoint(contract_info: Dict[str, Any], intake_manifest_path: Path, anomalies: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Create an honest initial result.json containing all contract keys so partial state is preserved early."""
    checkpoint: Dict[str, Any] = {}
    for field in contract_info.get("required_fields", []):
        checkpoint[field] = None
    checkpoint["case_id"] = contract_info.get("case_id") or "unknown_case_id"
    checkpoint["status"] = "in_progress"
    checkpoint["generated_at_utc"] = utc_now_iso()
    checkpoint["limits"] = [
        "Stage 0 intake checkpoint only; cleaning, statistical analysis, plotting, and final report not yet completed."
    ]
    checkpoint["sources"] = {"intake_manifest": str(intake_manifest_path)}
    checkpoint["uncertainty"] = ["Analysis in progress; no final inferences yet."]
    checkpoint["change_records"] = [
        {"stage": "stage_0_intake", "timestamp_utc": utc_now_iso(), "summary": "Discovered inputs and recorded raw SHA-256 snapshots."}
    ]
    checkpoint["anomalies_summary"] = {"count": len(anomalies)}
    return checkpoint


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 0: Intake discovery and raw data snapshotting.")
    parser.add_argument("--input-dir", type=Path, default=Path("/input"), help="Directory containing case.json, task.md, and raw data.")
    parser.add_argument("--work-dir", type=Path, default=Path("/app/work"), help="Working directory for intermediate audit artifacts.")
    parser.add_argument("--output-dir", type=Path, default=Path("/app/output"), help="Final output directory for early checkpoint.")
    parser.add_argument("--no-checkpoint", action="store_true", help="Do not write initial checkpoint result.json to output-dir.")
    args = parser.parse_args()

    ensure_dir(args.work_dir)
    ensure_dir(args.output_dir)

    anomalies: List[Dict[str, Any]] = []
    input_dir = args.input_dir
    if not input_dir.exists():
        anomalies.append(
            make_anomaly(
                category="missing_input_dir",
                severity="error",
                source=str(input_dir),
                message=f"Input directory does not exist: {input_dir}",
                action_taken="recorded_error",
                needs_human_review=True,
            )
        )
        manifest = {
            "schema_version": SCHEMA_VERSION,
            "status": "error",
            "environment": collect_environment_info(),
            "anomalies": anomalies,
        }
        write_json(args.work_dir / "intake_manifest.json", manifest)
        print(json.dumps({"status": "error", "message": f"Input dir missing: {input_dir}"}))
        return 1

    all_files = sorted([p for p in input_dir.rglob("*") if p.is_file()])
    inventory: List[Dict[str, Any]] = []
    case_json_path: Optional[Path] = None
    task_md_path: Optional[Path] = None
    data_dict_paths: List[Path] = []
    tabular_profiles: List[Dict[str, Any]] = []
    sqlite_profiles: List[Dict[str, Any]] = []

    for fpath in all_files:
        rel = fpath.relative_to(input_dir).as_posix()
        ext = fpath.suffix.lower()
        rec = {
            "relative_path": rel,
            "absolute_path": str(fpath.resolve()),
            "size_bytes": fpath.stat().st_size,
            "sha256": sha256_file(fpath),
            "extension": ext,
        }
        inventory.append(rec)

        low_name = fpath.name.lower()
        if low_name == "case.json" and case_json_path is None:
            case_json_path = fpath
        elif low_name in ("task.md", "instruction.md") and task_md_path is None:
            task_md_path = fpath
        elif "dict" in low_name or "schema" in low_name or "metadata" in low_name:
            data_dict_paths.append(fpath)

        if ext in SQLITE_EXTS:
            sqlite_profiles.append(profile_sqlite_quick(fpath, anomalies))
        elif ext in TABULAR_EXTS:
            tabular_profiles.append(profile_tabular(fpath, anomalies))
        elif ext == ".json" and fpath != case_json_path and fpath not in data_dict_paths:
            # Check if JSON holds tabular records
            try:
                obj = read_json(fpath)
                if isinstance(obj, list) and obj and isinstance(obj[0], dict):
                    tabular_profiles.append(profile_tabular(fpath, anomalies))
            except Exception as exc:
                anomalies.append(
                    make_anomaly(
                        category="json_parse_failure",
                        severity="warning",
                        source=str(fpath),
                        message=f"Could not parse JSON file: {exc}",
                        action_taken="flagged_only",
                    )
                )

    case_data: Any = None
    if case_json_path is not None:
        try:
            case_data = read_json(case_json_path)
        except Exception as exc:
            anomalies.append(
                make_anomaly(
                    category="case_json_parse_error",
                    severity="error",
                    source=str(case_json_path),
                    message=f"Failed to parse case.json: {exc}",
                    action_taken="recorded_error",
                    needs_human_review=True,
                )
            )
    else:
        anomalies.append(
            make_anomaly(
                category="missing_case_json",
                severity="warning",
                source=str(input_dir),
                message="No case.json found in input directory.",
                action_taken="flagged_only",
            )
        )

    contract_info = extract_contract_fields(case_data)
    task_md_full: Optional[str] = None
    task_md_preview: Optional[str] = None
    if task_md_path is not None:
        text, enc, notes = detect_encoding_and_read_text(task_md_path)
        task_md_full = text
        task_md_preview = text[:2000]

    question_index = extract_question_index(case_data, task_md_full, contract_info)
    write_json(
        args.work_dir / "question_index.json",
        {
            "schema_version": SCHEMA_VERSION,
            "generated_at_utc": utc_now_iso(),
            "case_id": contract_info.get("case_id"),
            "question_count": len(question_index),
            "questions": question_index,
        },
    )

    manifest_path = args.work_dir / "intake_manifest.json"
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "stage": "stage_0_intake",
        "generated_at_utc": utc_now_iso(),
        "input_dir": str(input_dir.resolve()),
        "environment": collect_environment_info(),
        "case_json_path": str(case_json_path.resolve()) if case_json_path else None,
        "task_md_path": str(task_md_path.resolve()) if task_md_path else None,
        "data_dictionary_paths": [str(p.resolve()) for p in data_dict_paths],
        "contract": contract_info,
        "question_index_path": str((args.work_dir / "question_index.json").resolve()),
        "question_count": len(question_index),
        "task_md_preview": task_md_preview,
        "file_inventory": inventory,
        "tabular_profiles": tabular_profiles,
        "sqlite_profiles": sqlite_profiles,
        "anomalies": anomalies,
    }
    write_json(manifest_path, manifest)

    # Also write raw_snapshots.json for direct provenance citation
    write_json(
        args.work_dir / "raw_snapshots.json",
        {
            "generated_at_utc": utc_now_iso(),
            "input_dir": str(input_dir.resolve()),
            "files": inventory,
        },
    )

    if not args.no_checkpoint:
        result_path = args.output_dir / "result.json"
        if not result_path.exists():
            checkpoint = build_early_checkpoint(contract_info, manifest_path, anomalies)
            write_json(result_path, checkpoint)

    summary = {
        "status": "ok",
        "case_id": contract_info.get("case_id"),
        "required_contract_fields": contract_info.get("required_fields"),
        "files_found": len(inventory),
        "tabular_files": len(tabular_profiles),
        "sqlite_databases": len(sqlite_profiles),
        "anomalies_flagged": len(anomalies),
        "manifest_path": str(manifest_path),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
