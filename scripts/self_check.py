#!/usr/bin/env python3
"""Automated self-check and fault-injection verification suite for the Skill.

Runs in an isolated temporary directory without modifying Skill files:
  1. End-to-end minimal synthetic case (Stage 0 -> Stage 1b SQLite -> Stage 1 Clean
     -> Stage 2 Stats -> Stage 3 Plots -> Stage 4 Report Backfill & Contract Validation)
  2. Repeat-run determinism check (identical cleaned CSV SHA-256 & stats metrics)
  3. Empty CSV (0 bytes & header-only) graceful handling
  4. Missing required columns & missing group/target column graceful handling
  5. GBK / UTF-8-BOM encoding and semicolon delimiter sniffing
  6. Mixed-type coercion failure audit (zero silent coercion)
  7. Zero-variance / constant column & division-by-zero protection
  8. SQLite read-only write-blocking & invalid SQL error capture + typeof()/FK checks
  9. Strict JSON guard (NaN/Inf converted cleanly on write, rejected on validation)
 10. SSOT number-drift detection & missing output_contract field detection
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from _common import read_json, sha256_file, write_json  # noqa: E402


def run_script(script_name: str, args: List[str]) -> Tuple[int, str, str]:
    cmd = [sys.executable, "-B", str(SCRIPT_DIR / script_name)] + args
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return proc.returncode, proc.stdout, proc.stderr


def build_example_sqlite(sql_path: Path, db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(sql_path.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def test_1_end_to_end_minimal_case(tmp: Path) -> Dict[str, Any]:
    ex_dir = SKILL_ROOT / "examples" / "minimal_case"
    work = tmp / "t1_work"
    out = tmp / "t1_out"
    input_copy = tmp / "t1_input"
    input_copy.mkdir(parents=True)
    for fn in ("case.json", "task.md", "data_dictionary.json", "lab_catalyst_raw.csv", "lab_experiments.sql"):
        (input_copy / fn).write_text((ex_dir / fn).read_text(encoding="utf-8"), encoding="utf-8")

    # Materialize SQLite DB from UTF-8 SQL seed
    db_path = input_copy / "lab_experiments.db"
    build_example_sqlite(input_copy / "lab_experiments.sql", db_path)

    # Stage 0: Intake discovery + early checkpoint
    rc, so, se = run_script("intake_discover.py", ["--input-dir", str(input_copy), "--work-dir", str(work), "--output-dir", str(out)])
    assert rc == 0, f"intake_discover failed: {se}"
    manifest = read_json(work / "intake_manifest.json")
    assert manifest["contract"]["case_id"] == "example-catalyst-001"
    assert (out / "result.json").exists(), "Early checkpoint result.json missing"
    assert read_json(out / "result.json")["status"] == "in_progress"

    # Stage 1b: SQLite audit
    rc, so, se = run_script(
        "sqlite_audit.py",
        [
            "--db",
            str(db_path),
            "--out-dir",
            str(out),
            "--sql",
            "SELECT b.catalyst, COUNT(*) AS n_runs, AVG(CASE WHEN typeof(r.yield_pct) IN ('integer','real') THEN r.yield_pct END) AS avg_yield FROM catalyst_runs r LEFT JOIN batches b ON r.batch_id = b.batch_id GROUP BY b.catalyst ORDER BY b.catalyst",
            "--query-name",
            "catalyst_summary",
        ],
    )
    assert rc == 0, f"sqlite_audit failed: {se}"
    sq_audit = read_json(out / "sqlite_audit.json")
    sq_cats = {a["category"] for a in sq_audit["anomalies"]}
    assert "sqlite_text_in_numeric_column" in sq_cats, f"Expected sqlite_text_in_numeric_column, got {sq_cats}"
    assert "sqlite_foreign_key_violation" in sq_cats, f"Expected sqlite_foreign_key_violation, got {sq_cats}"

    # Stage 1: Cleaning with declarative rules
    rules = {
        "strip_column_whitespace": True,
        "column_rename": {
            "Catalyst Type": "catalyst",
            "Temp_C": "temp_c",
            "Yield_pct": "yield_pct",
            "Selectivity_pct": "selectivity_pct",
        },
        "required_columns": ["run_id", "catalyst", "temp_c", "pressure_bar", "yield_pct", "selectivity_pct"],
        "categorical_columns": ["run_id", "catalyst"],
        "duplicate_policy": "drop_exact_keep_first",
        "missing_policy": {"default": "flag_only"},
        "domain_checks": {"yield_pct": {"min": 0, "max": 100}},
        "outlier_method": "iqr",
        "outlier_threshold": 1.5,
        "outlier_action": "flag_only",
    }
    rules_path = work / "cleaning_rules.json"
    write_json(rules_path, rules)
    rc, so, se = run_script("clean_and_audit.py", ["--input", str(input_copy / "lab_catalyst_raw.csv"), "--out-dir", str(out), "--rules", str(rules_path)])
    assert rc == 0, f"clean_and_audit failed: {se}"
    clean_log = read_json(out / "cleaning_audit_log.json")
    assert clean_log["metrics"]["clean.raw_rows"] == 25
    assert clean_log["metrics"]["clean.final_rows"] == 24
    assert clean_log["metrics"]["clean.duplicates_dropped"] == 1
    assert clean_log["metrics"]["clean.coercion_failure_columns"] == 1

    # Stage 2: Statistical analysis + sensitivity
    rc, so, se = run_script(
        "stat_analyze.py",
        [
            "--input",
            str(out / "cleaned_data.csv"),
            "--out-dir",
            str(out),
            "--group-col",
            "catalyst",
            "--targets",
            "yield_pct,selectivity_pct",
            "--regression-target",
            "yield_pct",
            "--predictors",
            "temp_c,pressure_bar",
            "--sensitivity-masks",
            str(out / "sensitivity_masks.json"),
        ],
    )
    assert rc == 0, f"stat_analyze failed: {se}"
    stats_res = read_json(out / "stats_results.json")
    assert stats_res["group_comparisons"]["yield_pct"]["status"] == "ok"
    assert len(stats_res["group_comparisons"]["yield_pct"]["tests"]["pairwise_posthoc"]) == 3
    assert stats_res["regression"]["status"] == "ok"

    # Stage 3: Plots + verification
    for ctype, extra in [
        ("group_compare", ["--input", str(out / "cleaned_data.csv"), "--x", "catalyst", "--y", "yield_pct", "--y-unit", "%", "--stats-json", str(out / "stats_results.json"), "--out", str(out / "fig_group_yield.png")]),
        ("scatter_reg", ["--input", str(out / "cleaned_data.csv"), "--x", "temp_c", "--y", "yield_pct", "--out", str(out / "fig_temp_yield.png")]),
        ("corr_heatmap", ["--input", str(out / "cleaned_data.csv"), "--out", str(out / "fig_corr.png")]),
        ("audit_flow", ["--audit-json", str(out / "cleaning_audit_log.json"), "--out", str(out / "fig_audit_flow.png")]),
    ]:
        rc, so, se = run_script("plot_builder.py", ["--chart-type", ctype, "--manifest", str(out / "figures_manifest.json")] + extra)
        assert rc == 0, f"plot_builder ({ctype}) failed: {se}\n{so}"

    # Stage 4: SSOT Report backfill + result.json assembly + validation + reproduce.sh
    report_tpl = work / "report_case.template.md"
    report_tpl.write_text(
        (SKILL_ROOT / "templates" / "report.template.md").read_text(encoding="utf-8")
        + "\n### Case Metrics Backfill\n"
        + "- Mean yield_pct: {{desc.yield_pct.mean:.2f}}% (n={{desc.yield_pct.n}})\n"
        + "- Primary group test: {{group.yield_pct.by.catalyst.primary_test}} (p={{group.yield_pct.by.catalyst.primary_p:.4g}})\n"
        + "- OLS R^2: {{reg.yield_pct.r2:.4f}}\n",
        encoding="utf-8",
    )

    final_result = {
        "case_id": "example-catalyst-001",
        "status": "complete",
        "summary": "Synthetic catalyst analysis completed end-to-end with auditable cleaning, SQLite integrity check, assumption-checked statistics, and verified plots.",
        "sources": {
            "raw_snapshots": str(work / "raw_snapshots.json"),
            "cleaning_audit_log": str(out / "cleaning_audit_log.json"),
            "stats_results": str(out / "stats_results.json"),
            "sqlite_audit": str(out / "sqlite_audit.json"),
            "figures_manifest": str(out / "figures_manifest.json"),
        },
        "cleaning_summary": clean_log["metrics"],
        "statistical_findings": {
            "yield_group_test": stats_res["group_comparisons"]["yield_pct"]["tests"]["primary_test"],
            "yield_group_p": stats_res["group_comparisons"]["yield_pct"]["tests"]["primary_p_value"],
            "ols_r2": stats_res["regression"]["r2"],
        },
        "key_metrics": {
            "clean.raw_rows": clean_log["metrics"]["clean.raw_rows"],
            "clean.final_rows": clean_log["metrics"]["clean.final_rows"],
            "desc.yield_pct.mean": stats_res["metrics"]["desc.yield_pct.mean"],
            "reg.yield_pct.r2": stats_res["metrics"]["reg.yield_pct.r2"],
        },
        "anomalies": read_json(out / "anomaly_register.json")["anomalies"] + sq_audit["anomalies"],
        "uncertainty": [
            "Two missing/unparseable yield_pct cells (R12='N/A', R14='approx_82') reduced inferential n from 24 to 22.",
            "R24 (yield_pct=98.5% in Cat_C) is an extreme value; verify against lab notebook.",
            "temp_c and pressure_bar are perfectly collinear in this synthetic design (VIF flagged).",
        ],
        "change_records": clean_log["steps"],
        "artifacts": {
            "cleaned_data_path": str(out / "cleaned_data.csv"),
            "report_path": str(out / "report.md"),
            "reproduce_script_path": str(out / "reproduce.sh"),
            "figures": [
                str(out / "fig_group_yield.png"),
                str(out / "fig_temp_yield.png"),
                str(out / "fig_corr.png"),
                str(out / "fig_audit_flow.png"),
            ],
        },
    }
    write_json(out / "result.json", final_result)
    cmds_path = work / "commands.json"
    write_json(cmds_path, ["python3 scripts/intake_discover.py ...", "python3 scripts/clean_and_audit.py ..."])

    rc, so, se = run_script(
        "report_and_validate.py",
        [
            "--metrics-json",
            str(out / "cleaning_audit_log.json"),
            "--metrics-json",
            str(out / "stats_results.json"),
            "--metrics-json",
            str(out / "sqlite_audit.json"),
            "--report-template",
            str(report_tpl),
            "--report-out",
            str(out / "report.md"),
            "--result-json",
            str(out / "result.json"),
            "--case-json",
            str(input_copy / "case.json"),
            "--output-dir",
            str(out),
            "--commands-json",
            str(cmds_path),
            "--raw-snapshots",
            str(work / "raw_snapshots.json"),
            "--reproduce-out",
            str(out / "reproduce.sh"),
        ],
    )
    assert rc == 0, f"report_and_validate failed: {se}\n{so}"
    val = read_json(out / "validation_report.json")
    assert val["passed"] is True, f"Validation did not pass: {val}"
    assert (out / "reproduce.sh").exists()
    return {
        "passed": True,
        "cleaned_sha256": sha256_file(out / "cleaned_data.csv"),
        "stats_metrics": stats_res["metrics"],
        "clean_metrics": clean_log["metrics"],
        "final_result_sample": final_result,
    }


def test_2_repeat_run_determinism(tmp: Path, ref_sha: str, ref_metrics: Dict[str, Any]) -> Dict[str, Any]:
    ex_dir = SKILL_ROOT / "examples" / "minimal_case"
    out2 = tmp / "t2_out"
    rules_path = tmp / "t2_rules.json"
    write_json(
        rules_path,
        {
            "strip_column_whitespace": True,
            "column_rename": {
                "Catalyst Type": "catalyst",
                "Temp_C": "temp_c",
                "Yield_pct": "yield_pct",
                "Selectivity_pct": "selectivity_pct",
            },
            "categorical_columns": ["run_id", "catalyst"],
            "duplicate_policy": "drop_exact_keep_first",
        },
    )
    rc1, _, se1 = run_script("clean_and_audit.py", ["--input", str(ex_dir / "lab_catalyst_raw.csv"), "--out-dir", str(out2), "--rules", str(rules_path)])
    assert rc1 == 0, se1
    rc2, _, se2 = run_script(
        "stat_analyze.py",
        [
            "--input",
            str(out2 / "cleaned_data.csv"),
            "--out-dir",
            str(out2),
            "--group-col",
            "catalyst",
            "--targets",
            "yield_pct,selectivity_pct",
            "--regression-target",
            "yield_pct",
            "--predictors",
            "temp_c,pressure_bar",
            "--sensitivity-masks",
            str(out2 / "sensitivity_masks.json"),
        ],
    )
    assert rc2 == 0, se2
    sha2 = sha256_file(out2 / "cleaned_data.csv")
    metrics2 = read_json(out2 / "stats_results.json")["metrics"]
    assert sha2 == ref_sha, f"Non-deterministic cleaned CSV hash: {sha2} vs {ref_sha}"
    assert metrics2 == ref_metrics, f"Non-deterministic statistical metrics: diff keys {set(metrics2) ^ set(ref_metrics)}"
    return {"passed": True}


def test_3_empty_csv(tmp: Path) -> Dict[str, Any]:
    empty_file = tmp / "empty.csv"
    empty_file.write_text("", encoding="utf-8")
    out = tmp / "t3_out"
    rc, _, se = run_script("clean_and_audit.py", ["--input", str(empty_file), "--out-dir", str(out)])
    assert rc == 0, f"Empty CSV crashed: {se}"
    log = read_json(out / "cleaning_audit_log.json")
    assert log["status"] == "empty_input"
    assert any(a["category"] == "empty_table" for a in log["anomalies"])
    return {"passed": True}


def test_4_missing_columns(tmp: Path) -> Dict[str, Any]:
    csv_p = tmp / "missing_col.csv"
    csv_p.write_text("id,val\n1,10\n2,20\n3,30\n4,40\n", encoding="utf-8")
    rules_p = tmp / "t4_rules.json"
    write_json(rules_p, {"required_columns": ["id", "val", "nonexistent_col"]})
    out = tmp / "t4_out"
    rc, _, se = run_script("clean_and_audit.py", ["--input", str(csv_p), "--out-dir", str(out), "--rules", str(rules_p)])
    assert rc == 0, se
    anoms = read_json(out / "anomaly_register.json")["anomalies"]
    assert any(a["category"] == "missing_required_columns" for a in anoms)
    rc2, _, se2 = run_script("stat_analyze.py", ["--input", str(out / "cleaned_data.csv"), "--out-dir", str(out), "--group-col", "ghost_group", "--targets", "val,ghost_target"])
    assert rc2 == 0, se2
    sanoms = read_json(out / "stats_results.json")["anomalies"]
    cats = {a["category"] for a in sanoms}
    assert "missing_group_column" in cats and "missing_target_column" in cats
    return {"passed": True}


def test_5_gbk_and_semicolon(tmp: Path) -> Dict[str, Any]:
    gbk_p = tmp / "gbk_semi.csv"
    gbk_p.write_bytes("样品;温度;强度\nA1;25;10.5\nA2;30;12.1\nA3;35;14.0\n".encode("gb18030"))
    out = tmp / "t5_out"
    rc, _, se = run_script("clean_and_audit.py", ["--input", str(gbk_p), "--out-dir", str(out)])
    assert rc == 0, se
    log = read_json(out / "cleaning_audit_log.json")
    assert log["raw_snapshot"]["delimiter"] == ";"
    assert log["raw_snapshot"]["encoding"] == "gb18030"
    assert log["metrics"]["clean.final_rows"] == 3
    return {"passed": True}


def test_6_mixed_type_coercion(tmp: Path) -> Dict[str, Any]:
    p = tmp / "mixed.csv"
    p.write_text("grp,x\nA,1.0\nA,2.0\nA,bad_token\nB,3.0\nB,4.0\nB,5.0\n", encoding="utf-8")
    out = tmp / "t6_out"
    rc, _, se = run_script("clean_and_audit.py", ["--input", str(p), "--out-dir", str(out)])
    assert rc == 0, se
    anoms = read_json(out / "anomaly_register.json")["anomalies"]
    coerc = [a for a in anoms if a["category"] == "type_coercion_failure"]
    assert len(coerc) == 1 and coerc[0]["sample_affected_rows"] == [2]
    return {"passed": True}


def test_7_zero_variance_div_zero(tmp: Path) -> Dict[str, Any]:
    p = tmp / "const.csv"
    p.write_text("grp,const_x,y\nA,5,10\nA,5,10\nA,5,10\nB,5,10\nB,5,10\nB,5,10\n", encoding="utf-8")
    out = tmp / "t7_out"
    rc, _, se = run_script("stat_analyze.py", ["--input", str(p), "--out-dir", str(out), "--group-col", "grp", "--regression-target", "y", "--predictors", "const_x"])
    assert rc == 0, f"Zero variance crashed stat_analyze: {se}"
    sr = read_json(out / "stats_results.json")
    assert sr["descriptives"]["const_x"]["sd"] == 0.0
    return {"passed": True}


def test_8_sqlite_readonly_and_bad_sql(tmp: Path) -> Dict[str, Any]:
    db_p = tmp / "ro_test.db"
    build_example_sqlite(SKILL_ROOT / "examples" / "minimal_case" / "lab_experiments.sql", db_p)
    before_sha = sha256_file(db_p)
    q_json = tmp / "bad_queries.json"
    write_json(
        q_json,
        [
            {"name": "attempt_delete", "sql": "DELETE FROM batches;"},
            {"name": "syntax_error", "sql": "SELECT nonexistent_col FROM nonexistent_table;"},
            {"name": "valid_count", "sql": "SELECT COUNT(*) AS n FROM batches;"},
        ],
    )
    out = tmp / "t8_out"
    rc, _, se = run_script("sqlite_audit.py", ["--db", str(db_p), "--out-dir", str(out), "--queries-json", str(q_json)])
    assert rc == 0, se
    after_sha = sha256_file(db_p)
    assert before_sha == after_sha, "SQLite DB was mutated!"
    sq = read_json(out / "sqlite_audit.json")
    statuses = {q["query_name"]: q["status"] for q in sq["queries"]}
    assert statuses["attempt_delete"] == "blocked_write_sql"
    assert statuses["syntax_error"] == "sql_error"
    assert statuses["valid_count"] == "ok"
    return {"passed": True}


def test_9_strict_json_nan_guard(tmp: Path) -> Dict[str, Any]:
    p = tmp / "nan_test.json"
    warnings = write_json(p, {"ok": 1.23, "bad_nan": float("nan"), "bad_inf": float("inf")})
    assert len(warnings) == 2
    parsed = read_json(p)
    assert parsed["bad_nan"] is None and parsed["bad_inf"] is None

    # Now verify validator rejects raw NaN in result.json
    bad_res = tmp / "bad_result.json"
    bad_res.write_text('{"case_id": "x", "val": NaN}\n', encoding="utf-8")
    rc, _, _ = run_script("report_and_validate.py", ["--result-json", str(bad_res), "--output-dir", str(tmp / "t9_out")])
    assert rc == 2, "Validator must reject non-standard NaN JSON!"
    return {"passed": True}


def test_10_drift_and_contract_detection(tmp: Path) -> Dict[str, Any]:
    metrics_p = tmp / "m.json"
    write_json(metrics_p, {"metrics": {"desc.yield.mean": 70.5}})
    case_p = tmp / "c.json"
    write_json(case_p, {"case_id": "case-99", "output_contract": {"required_fields": ["case_id", "status", "mandatory_field"]}})

    # Inject BOTH numeric drift (99.9 != 70.5) AND missing mandatory_field
    rep_p = tmp / "drift_report.md"
    rep_p.write_text("Yield mean was 99.9 <!-- metric:desc.yield.mean=99.9 -->\n", encoding="utf-8")
    res_p = tmp / "incomplete_result.json"
    write_json(res_p, {"case_id": "case-99", "status": "complete", "key_metrics": {"desc.yield.mean": 99.9}})

    rc, _, _ = run_script(
        "report_and_validate.py",
        ["--metrics-json", str(metrics_p), "--reconcile-report", str(rep_p), "--result-json", str(res_p), "--case-json", str(case_p), "--output-dir", str(tmp / "t10_out")],
    )
    assert rc == 2, "Validator must fail (exit code 2) on numeric drift and missing contract field!"
    val = read_json(tmp / "t10_out" / "validation_report.json")
    assert val["passed"] is False
    assert any("mandatory_field" in e for e in val["errors"])
    assert val["reconciliation"]["mismatch_count"] == 1
    assert val["reconciliation"]["warnings"][0]["issue"] == "structured_claim_mismatch"
    return {"passed": True}


def test_11_namespace_isolation_tolerance_and_visible_reconcile(tmp: Path) -> Dict[str, Any]:
    import report_and_validate as rv

    f1 = tmp / "t11_primary.json"
    f2 = tmp / "t11_sens.json"
    write_json(f1, {"metrics": {"n": 30, "mean": 9.0, "p": 0.0504}})
    write_json(f2, {"metrics": {"n": 27, "mean": 8.2, "p": 0.0496}})
    collided = False
    try:
        rv.load_merged_metrics([f1, f2])
    except rv.MetricCollisionError:
        collided = True
    assert collided, "Must raise MetricCollisionError on colliding bare keys!"

    m12, _, _ = rv.load_merged_metrics([f"primary={f1}", f"sensitivity={f2}"])
    m21, _, _ = rv.load_merged_metrics([f"sensitivity={f2}", f"primary={f1}"])
    assert m12 == m21 and m12["primary.n"] == 30 and m12["sensitivity.n"] == 27

    assert not rv.values_match(999, 1000, metric_id="primary.n")[0]
    assert not rv.values_match(0.0496, 0.0504, metric_id="primary.p")[0]
    assert not rv.values_match(-1.2, 1.2, metric_id="primary.mean_diff")[0]

    bad_rep = tmp / "t11_unmarked.md"
    bad_rep.write_text("主分析样本量 n=300、均值 999 mg。\n", encoding="utf-8")
    rec_bad = rv.reconcile_report_and_metrics(bad_rep, None, {"primary.n": 30, "primary.mean": 9.0})
    assert rec_bad["passed"] and rec_bad["mismatch_count"] == 0
    assert sum(w["issue"] == "visible_prose_mismatch" for w in rec_bad["warnings"]) >= 2

    zero_rep = tmp / "t11_zero.md"
    zero_rep.write_text("Observed 300 units overall.\n", encoding="utf-8")
    rec_zero = rv.reconcile_report_and_metrics(zero_rep, None, {"primary.n": 30})
    assert rec_zero["passed"] and rec_zero["coverage_status"] == "unverified_zero_checks"
    return {"passed": True}


def test_12_sqlite_join_duplicate_weighting(tmp: Path) -> Dict[str, Any]:
    import report_and_validate as rv

    db_p = tmp / "t12_join.db"
    conn = sqlite3.connect(db_p)
    conn.executescript(
        "CREATE TABLE subjects (subject_id TEXT PRIMARY KEY, grp TEXT, val REAL);"
        "CREATE TABLE logs (log_id INTEGER PRIMARY KEY, subject_id TEXT);"
        "INSERT INTO subjects VALUES ('S1','A',10),('S2','A',20),('S3','B',15),('S4','B',15);"
        "INSERT INTO logs VALUES (1,'S1'),(2,'S2'),(3,'S2'),(4,'S2'),(5,'S3'),(6,'S4');"
    )
    conn.close()
    qj = tmp / "t12_q.json"
    write_json(qj, [
        {"name": "naive_join", "sample_unit_col": "subject_id", "sql": "SELECT s.subject_id, s.grp, s.val FROM subjects s JOIN logs l ON s.subject_id=l.subject_id;"},
        {"name": "entity_grain", "sample_unit_col": "subject_id", "sql": "SELECT s.subject_id, s.grp, s.val, COUNT(l.log_id) AS n_logs FROM subjects s LEFT JOIN logs l ON s.subject_id=l.subject_id GROUP BY s.subject_id, s.grp, s.val;"},
    ])
    out = tmp / "t12_out"
    rc, _, se = run_script("sqlite_audit.py", ["--db", str(db_p), "--out-dir", str(out), "--queries-json", str(qj)])
    assert rc == 0, se
    sq = read_json(out / "sqlite_audit.json")
    assert [a["source"] for a in sq["anomalies"] if a["category"] == "sqlite_join_fanout_duplicate_weighting"] == ["naive_join"]
    raw_chk = rv.independent_raw_verification({
        "name": "join_chk", "source_type": "sqlite", "db_path": str(db_p),
        "sql": "SELECT s.subject_id, s.val FROM subjects s JOIN logs l ON s.subject_id=l.subject_id",
        "sample_unit_col": "subject_id", "target_col": "val", "n_metric_id": "primary.n",
    }, {"primary.n": 6})
    assert not raw_chk["passed"]
    return {"passed": True}


def test_13_partial_query_failure_preservation(tmp: Path) -> Dict[str, Any]:
    db_p = tmp / "t13_partial.db"
    conn = sqlite3.connect(db_p)
    conn.executescript("CREATE TABLE items (id TEXT, grp TEXT, y REAL); INSERT INTO items VALUES ('1','A',10),('2','A',12),('3','B',20),('4','B',22);")
    conn.close()
    qj = tmp / "t13_q.json"
    write_json(qj, [
        {"name": "q1_ok", "question_id": "Q1", "sql": "SELECT * FROM items;"},
        {"name": "q2_fail", "question_id": "Q2", "sql": "SELECT * FROM nonexistent_table;"},
    ])
    out = tmp / "t13_out"
    rc, _, se = run_script("sqlite_audit.py", ["--db", str(db_p), "--out-dir", str(out), "--queries-json", str(qj)])
    assert rc == 0, se
    assert read_json(out / "sqlite_audit.json")["status"] == "partial_with_query_errors"
    rc2, _, se2 = run_script("stat_analyze.py", ["--input", str(out / "query_q1_ok.csv"), "--out-dir", str(out), "--group-col", "grp", "--targets", "y", "--namespace", "primary"])
    assert rc2 == 0, se2
    st = read_json(out / "stats_results.json")
    rep = out / "report.md"
    rep.write_text(f"Q1 n={st['metrics']['primary.n']} <!-- metric:primary.n={st['metrics']['primary.n']} -->\nQ2 failed: missing table.\n", encoding="utf-8")
    case_p = tmp / "t13_case.json"
    write_json(case_p, {"case_id": "t13", "output_contract": {"required_fields": ["case_id", "status", "limits", "questions"]}})
    res_p = out / "result.json"
    write_json(res_p, {
        "case_id": "t13", "status": "partial", "limits": ["Q2 table missing"], "sources": ["t13_partial.db"],
        "uncertainty": ["Q2 missing"], "change_records": ["Retained Q1"],
        "key_metrics": {"primary.n": st["metrics"]["primary.n"]},
        "questions": [
            {"question_id": "Q1", "status": "answered", "primary_n_metric": "primary.n", "reported_n": 4},
            {"question_id": "Q2", "status": "unanswerable", "unanswerable_reason": "missing table"},
        ],
    })
    rc3, so3, se3 = run_script("report_and_validate.py", [
        "--metrics-json", str(out / "stats_results.json"), "--reconcile-report", str(rep),
        "--result-json", str(res_p), "--case-json", str(case_p), "--output-dir", str(out),
    ])
    assert rc3 == 0, f"{so3}\n{se3}"
    return {"passed": True}


def main() -> int:
    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="sci_skill_selfcheck_") as td:
        tmp = Path(td)
        t1 = test_1_end_to_end_minimal_case(tmp)
        results.append({"test": "1_end_to_end_minimal_case", "passed": True})
        test_2_repeat_run_determinism(tmp, t1["cleaned_sha256"], t1["stats_metrics"])
        results.append({"test": "2_repeat_run_determinism", "passed": True})
        test_3_empty_csv(tmp)
        results.append({"test": "3_empty_csv_handling", "passed": True})
        test_4_missing_columns(tmp)
        results.append({"test": "4_missing_columns_handling", "passed": True})
        test_5_gbk_and_semicolon(tmp)
        results.append({"test": "5_gbk_encoding_and_semicolon", "passed": True})
        test_6_mixed_type_coercion(tmp)
        results.append({"test": "6_mixed_type_coercion_audit", "passed": True})
        test_7_zero_variance_div_zero(tmp)
        results.append({"test": "7_zero_variance_div_zero", "passed": True})
        test_8_sqlite_readonly_and_bad_sql(tmp)
        results.append({"test": "8_sqlite_readonly_and_bad_sql", "passed": True})
        test_9_strict_json_nan_guard(tmp)
        results.append({"test": "9_strict_json_nan_guard", "passed": True})
        test_10_drift_and_contract_detection(tmp)
        results.append({"test": "10_drift_and_contract_detection", "passed": True})
        test_11_namespace_isolation_tolerance_and_visible_reconcile(tmp)
        results.append({"test": "11_namespace_isolation_tolerance_and_visible_reconcile", "passed": True})
        test_12_sqlite_join_duplicate_weighting(tmp)
        results.append({"test": "12_sqlite_join_duplicate_weighting", "passed": True})
        test_13_partial_query_failure_preservation(tmp)
        results.append({"test": "13_partial_query_failure_preservation", "passed": True})

    summary = {
        "status": "ALL_PASSED",
        "tests_run": len(results),
        "tests_passed": sum(1 for r in results if r["passed"]),
        "results": results,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
