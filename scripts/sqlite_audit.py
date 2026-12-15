#!/usr/bin/env python3
"""Stage 1b: Read-only SQLite schema introspector, integrity auditor, and query runner.

Guarantees:
- Always opens SQLite files in strict read-only mode (URI ?mode=ro + PRAGMA query_only=ON).
- Rejects write/DDL SQL commands before execution and records blocked attempts cleanly.
- Checks SQLite dynamic storage classes (typeof(col)) to catch hidden type mismatches
  (e.g. text tokens like 'NA' stored inside REAL/INTEGER columns).
- Checks PRAGMA foreign_key_check and primary-key uniqueness/nulls.
- Exports query results or full tables with exact SQL, row count, and SHA-256 provenance.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import (  # noqa: E402
    SCHEMA_VERSION,
    ensure_dir,
    make_anomaly,
    read_json,
    sha256_file,
    sha256_text,
    utc_now_iso,
    write_json,
)

FORBIDDEN_SQL_RE = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|REPLACE|DROP|ALTER|CREATE|ATTACH|DETACH|VACUUM|REINDEX|BEGIN|COMMIT|ROLLBACK)\b",
    re.IGNORECASE,
)


def is_readonly_sql(sql: str) -> bool:
    stripped = re.sub(r"--[^\n]*", "", sql)
    stripped = re.sub(r"/\*.*?\*/", "", stripped, flags=re.DOTALL).strip()
    if not stripped:
        return False
    # Disallow multi-statement SQL injection or mutation statements
    parts = [p.strip() for p in stripped.split(";") if p.strip()]
    for part in parts:
        if FORBIDDEN_SQL_RE.match(part):
            return False
        if re.match(r"^\s*PRAGMA\b.*=", part, re.IGNORECASE):
            return False
    return True


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def audit_database_schema(conn: sqlite3.Connection, db_path: Path, anomalies: List[Dict[str, Any]]) -> Dict[str, Any]:
    cur = conn.cursor()
    objects = cur.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
    ).fetchall()

    tables_out: List[Dict[str, Any]] = []
    for obj_type, name, ddl in objects:
        q_name = quote_ident(name)
        entry: Dict[str, Any] = {
            "type": obj_type,
            "name": name,
            "ddl": ddl,
            "row_count": None,
            "columns": [],
            "foreign_keys": [],
            "indexes": [],
        }
        try:
            row_count = cur.execute(f"SELECT COUNT(*) FROM {q_name}").fetchone()[0]
            entry["row_count"] = int(row_count)
            if row_count == 0:
                anomalies.append(
                    make_anomaly(
                        category="empty_sqlite_table",
                        severity="warning",
                        source=f"{db_path.name}::{name}",
                        message=f"SQLite {obj_type} '{name}' contains 0 rows.",
                        action_taken="flagged_only",
                    )
                )

            cols = cur.execute(f"PRAGMA table_info({q_name})").fetchall()
            pk_cols = [c[1] for c in cols if c[5] > 0]
            for cid, col_name, col_type, notnull, dflt_value, pk in cols:
                q_col = quote_ident(col_name)
                type_dist_rows = cur.execute(
                    f"SELECT typeof({q_col}), COUNT(*) FROM {q_name} GROUP BY typeof({q_col}) ORDER BY COUNT(*) DESC"
                ).fetchall()
                type_dist = {str(t): int(cnt) for t, cnt in type_dist_rows}
                null_cnt = type_dist.get("null", 0)
                non_null_types = [t for t in type_dist if t != "null"]
                col_entry = {
                    "cid": cid,
                    "name": col_name,
                    "declared_type": col_type,
                    "notnull": bool(notnull),
                    "default": dflt_value,
                    "pk_order": int(pk),
                    "null_count": null_cnt,
                    "storage_types": type_dist,
                }
                entry["columns"].append(col_entry)

                # Flag mixed storage types (excluding integer+real which SQLite uses interchangeably for numeric)
                numeric_only = set(non_null_types).issubset({"integer", "real"})
                if len(non_null_types) > 1 and not numeric_only:
                    anomalies.append(
                        make_anomaly(
                            category="sqlite_mixed_storage_type",
                            severity="warning",
                            source=f"{db_path.name}::{name}",
                            column=col_name,
                            message=(
                                f"Column '{col_name}' (declared {col_type or 'NONE'}) has mixed SQLite storage types: "
                                f"{type_dist}."
                            ),
                            action_taken="flagged_only",
                            needs_human_review=True,
                        )
                    )
                decl_upper = (col_type or "").upper()
                if any(k in decl_upper for k in ("INT", "REAL", "FLOA", "DOUB", "NUM")) and "text" in type_dist:
                    anomalies.append(
                        make_anomaly(
                            category="sqlite_text_in_numeric_column",
                            severity="warning",
                            source=f"{db_path.name}::{name}",
                            column=col_name,
                            message=(
                                f"Numeric-declared column '{col_name}' ({col_type}) contains {type_dist['text']} "
                                f"TEXT value(s) in SQLite."
                            ),
                            action_taken="flagged_only",
                            needs_human_review=True,
                        )
                    )

            if obj_type == "table":
                fks = cur.execute(f"PRAGMA foreign_key_list({q_name})").fetchall()
                entry["foreign_keys"] = [
                    {
                        "id": f[0],
                        "seq": f[1],
                        "ref_table": f[2],
                        "from_col": f[3],
                        "to_col": f[4],
                        "on_update": f[5],
                        "on_delete": f[6],
                    }
                    for f in fks
                ]
                idxs = cur.execute(f"PRAGMA index_list({q_name})").fetchall()
                entry["indexes"] = [
                    {"name": i[1], "unique": bool(i[2]), "origin": i[3]} for i in idxs
                ]
                # Check duplicate PK if declared
                if pk_cols and row_count > 0:
                    q_pk = ", ".join(quote_ident(c) for c in pk_cols)
                    distinct_pk = cur.execute(
                        f"SELECT COUNT(*) FROM (SELECT DISTINCT {q_pk} FROM {q_name})"
                    ).fetchone()[0]
                    if distinct_pk < row_count:
                        anomalies.append(
                            make_anomaly(
                                category="sqlite_duplicate_pk",
                                severity="error",
                                source=f"{db_path.name}::{name}",
                                message=f"Table '{name}' has duplicate primary key values ({distinct_pk} distinct vs {row_count} rows).",
                                action_taken="flagged_only",
                                needs_human_review=True,
                            )
                        )
        except Exception as exc:
            entry["audit_error"] = str(exc)
            anomalies.append(
                make_anomaly(
                    category="sqlite_table_audit_error",
                    severity="error",
                    source=f"{db_path.name}::{name}",
                    message=f"Error auditing '{name}': {exc}",
                    action_taken="recorded_error",
                    needs_human_review=True,
                )
            )
        tables_out.append(entry)

    # Foreign key integrity check across entire DB
    fk_violations: List[Dict[str, Any]] = []
    try:
        rows = cur.execute("PRAGMA foreign_key_check").fetchall()
        for r in rows:
            fk_violations.append({"table": r[0], "rowid": r[1], "parent": r[2], "fkid": r[3]})
        if fk_violations:
            anomalies.append(
                make_anomaly(
                    category="sqlite_foreign_key_violation",
                    severity="warning",
                    source=str(db_path.name),
                    message=f"PRAGMA foreign_key_check detected {len(fk_violations)} orphan foreign-key reference(s).",
                    affected_rows=[v["rowid"] for v in fk_violations],
                    action_taken="flagged_only",
                    needs_human_review=True,
                    details={"sample_violations": fk_violations[:10]},
                )
            )
    except Exception as exc:
        anomalies.append(
            make_anomaly(
                category="sqlite_fk_check_failed",
                severity="warning",
                source=str(db_path.name),
                message=f"PRAGMA foreign_key_check failed: {exc}",
                action_taken="recorded_error",
            )
        )

    return {
        "database_path": str(db_path.resolve()),
        "sha256": sha256_file(db_path),
        "size_bytes": db_path.stat().st_size,
        "table_count": sum(1 for t in tables_out if t["type"] == "table"),
        "view_count": sum(1 for t in tables_out if t["type"] == "view"),
        "objects": tables_out,
        "foreign_key_violations": fk_violations,
    }


def run_single_query(
    conn: sqlite3.Connection,
    name: str,
    sql: str,
    export_csv: Optional[Path],
    anomalies: List[Dict[str, Any]],
    sample_unit_col: Optional[str] = None,
    question_id: Optional[str] = None,
) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
        "query_name": name,
        "question_id": question_id,
        "sql": sql.strip(),
        "sql_sha256": sha256_text(sql.strip()),
        "executed_at_utc": utc_now_iso(),
        "status": "pending",
        "elapsed_ms": None,
        "columns": [],
        "row_count": 0,
        "join_fanout": None,
        "export_csv": None,
        "export_csv_sha256": None,
        "sample_rows": [],
        "error": None,
    }

    if not is_readonly_sql(sql):
        rec["status"] = "blocked_write_sql"
        rec["error"] = "Query rejected by read-only SQL guard (write/DDL operations are forbidden on raw databases)."
        anomalies.append(
            make_anomaly(
                category="sqlite_write_blocked",
                severity="error",
                source=name,
                message=rec["error"],
                action_taken="blocked_query",
            )
        )
        return rec

    t0 = time.perf_counter()
    try:
        cur = conn.cursor()
        cur.execute(sql)
        cols = [d[0] for d in (cur.description or [])]
        rows = cur.fetchall()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        rec["status"] = "ok"
        rec["elapsed_ms"] = elapsed_ms
        rec["columns"] = cols
        rec["row_count"] = len(rows)
        rec["sample_rows"] = [dict(zip(cols, r)) for r in rows[:10]] if cols else []

        # Detect multi-table JOIN duplicate-weighting / fan-out when sample_unit_col is specified
        # or when a JOIN query repeats an apparent entity identifier column
        is_join_sql = bool(re.search(r"\bJOIN\b", sql, re.IGNORECASE))
        check_unit_col = sample_unit_col
        if check_unit_col is None and is_join_sql and cols:
            for c in cols:
                cl = c.lower()
                if cl in ("id", "sample_id", "subject_id", "batch_id", "patient_id", "entity_id") or cl.endswith("_id"):
                    check_unit_col = c
                    break
        if check_unit_col and check_unit_col in cols and len(rows) > 0:
            col_idx = cols.index(check_unit_col)
            unit_vals = [r[col_idx] for r in rows if r[col_idx] is not None]
            distinct_units = len(set(unit_vals))
            if distinct_units > 0 and len(rows) > distinct_units:
                from collections import Counter
                counts = Counter(unit_vals)
                duped = [(k, v) for k, v in counts.items() if v > 1]
                fanout_info = {
                    "sample_unit_col": check_unit_col,
                    "joined_row_count": len(rows),
                    "distinct_sample_units": distinct_units,
                    "duplicated_unit_count": len(duped),
                    "fanout_ratio": round(len(rows) / distinct_units, 4),
                    "sample_duplicated_units": [{"unit": k, "row_multiplicity": v} for k, v in duped[:10]],
                }
                rec["join_fanout"] = fanout_info
                anomalies.append(
                    make_anomaly(
                        category="sqlite_join_fanout_duplicate_weighting",
                        severity="error" if is_join_sql or sample_unit_col else "warning",
                        source=name,
                        column=check_unit_col,
                        message=(
                            f"Query '{name}' returned {len(rows)} rows for only {distinct_units} distinct "
                            f"'{check_unit_col}' unit(s) (fan-out ratio {fanout_info['fanout_ratio']}x). "
                            f"Aggregating parent-level attributes directly on joined rows causes duplicate weighting; "
                            f"pre-aggregate child rows or deduplicate to '{check_unit_col}' grain first."
                        ),
                        action_taken="flagged_duplicate_weighting",
                        needs_human_review=True,
                        details=fanout_info,
                    )
                )

        if export_csv is not None:
            ensure_dir(export_csv.parent)
            with export_csv.open("w", encoding="utf-8", newline="") as f:
                writer = csv.writer(f)
                if cols:
                    writer.writerow(cols)
                writer.writerows(rows)
            rec["export_csv"] = str(export_csv.resolve())
            rec["export_csv_sha256"] = sha256_file(export_csv)

        if len(rows) == 0:
            anomalies.append(
                make_anomaly(
                    category="sqlite_empty_query_result",
                    severity="info",
                    source=name,
                    message=f"Query '{name}' returned 0 rows.",
                    action_taken="logged",
                )
            )
    except Exception as exc:
        rec["status"] = "sql_error"
        rec["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
        rec["error"] = f"{type(exc).__name__}: {exc}"
        anomalies.append(
            make_anomaly(
                category="sqlite_query_failure",
                severity="error",
                source=name,
                message=f"SQL query '{name}' failed: {rec['error']}",
                action_taken="recorded_error",
                needs_human_review=True,
                details={"sql": sql.strip()},
            )
        )
    return rec


def main() -> int:
    parser = argparse.ArgumentParser(description="Stage 1b: Read-only SQLite auditor & query runner.")
    parser.add_argument("--db", type=Path, required=True, help="Path to SQLite database file.")
    parser.add_argument("--out-dir", type=Path, required=True, help="Directory for audit log and exported CSVs.")
    parser.add_argument("--sql", type=str, default=None, help="Single read-only SQL query to execute.")
    parser.add_argument("--query-name", type=str, default="ad_hoc_query", help="Name for --sql query.")
    parser.add_argument("--queries-json", type=Path, default=None, help="JSON list of {name, sql, export_csv?} queries.")
    parser.add_argument("--export-table", action="append", default=[], help="Export entire table(s) to CSV.")
    args = parser.parse_args()

    ensure_dir(args.out_dir)
    anomalies: List[Dict[str, Any]] = []

    if not args.db.exists():
        anomalies.append(
            make_anomaly(
                category="sqlite_file_missing",
                severity="error",
                source=str(args.db),
                message=f"SQLite database file not found: {args.db}",
                action_taken="recorded_error",
                needs_human_review=True,
            )
        )
        write_json(
            args.out_dir / "sqlite_audit.json",
            {"schema_version": SCHEMA_VERSION, "status": "error", "anomalies": anomalies},
        )
        print(json.dumps({"status": "error", "error": f"Database not found: {args.db}"}))
        return 1

    uri = f"file:{args.db.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON;")
    except Exception as exc:
        anomalies.append(
            make_anomaly(
                category="sqlite_open_failure",
                severity="error",
                source=str(args.db),
                message=f"Failed to open SQLite database read-only: {exc}",
                action_taken="recorded_error",
                needs_human_review=True,
            )
        )
        write_json(
            args.out_dir / "sqlite_audit.json",
            {"schema_version": SCHEMA_VERSION, "status": "error", "anomalies": anomalies},
        )
        print(json.dumps({"status": "error", "error": str(exc)}))
        return 1

    try:
        schema_report = audit_database_schema(conn, args.db, anomalies)
        query_logs: List[Dict[str, Any]] = []

        for tbl in args.export_table:
            q_tbl = quote_ident(tbl)
            csv_path = args.out_dir / f"table_{tbl}.csv"
            query_logs.append(run_single_query(conn, f"export_table_{tbl}", f"SELECT * FROM {q_tbl}", csv_path, anomalies))

        if args.sql:
            csv_path = args.out_dir / f"query_{args.query_name}.csv"
            query_logs.append(run_single_query(conn, args.query_name, args.sql, csv_path, anomalies))

        if args.queries_json:
            q_list = read_json(args.queries_json)
            if not isinstance(q_list, list):
                raise ValueError("--queries-json must contain a JSON array of query objects.")
            for idx, item in enumerate(q_list):
                q_name = str(item.get("name") or f"query_{idx + 1}")
                q_sql = str(item.get("sql") or "")
                exp = item.get("export_csv")
                exp_path = (args.out_dir / exp) if exp else (args.out_dir / f"query_{q_name}.csv")
                query_logs.append(
                    run_single_query(
                        conn,
                        q_name,
                        q_sql,
                        exp_path,
                        anomalies,
                        sample_unit_col=item.get("sample_unit_col"),
                        question_id=item.get("question_id"),
                    )
                )
    finally:
        conn.close()

    had_query_failure = any(q["status"] != "ok" for q in query_logs)
    metrics = {
        f"sqlite.{args.db.stem}.table_count": schema_report["table_count"],
        f"sqlite.{args.db.stem}.view_count": schema_report["view_count"],
        f"sqlite.{args.db.stem}.fk_violation_count": len(schema_report["foreign_key_violations"]),
        f"sqlite.{args.db.stem}.queries_executed": len(query_logs),
        f"sqlite.{args.db.stem}.queries_succeeded": sum(1 for q in query_logs if q["status"] == "ok"),
    }
    for obj in schema_report["objects"]:
        if obj.get("row_count") is not None:
            metrics[f"sqlite.{args.db.stem}.{obj['name']}.row_count"] = obj["row_count"]
    for q in query_logs:
        metrics[f"sqlite.query.{q['query_name']}.row_count"] = q["row_count"]

    out_payload = {
        "schema_version": SCHEMA_VERSION,
        "stage": "stage_1b_sqlite_audit",
        "generated_at_utc": utc_now_iso(),
        "status": "partial_with_query_errors" if had_query_failure else "ok",
        "schema": schema_report,
        "queries": query_logs,
        "anomalies": anomalies,
        "metrics": metrics,
    }
    audit_path = args.out_dir / "sqlite_audit.json"
    write_json(audit_path, out_payload)
    print(
        json.dumps(
            {
                "status": out_payload["status"],
                "audit_path": str(audit_path),
                "tables": schema_report["table_count"],
                "queries_executed": len(query_logs),
                "anomalies": len(anomalies),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
