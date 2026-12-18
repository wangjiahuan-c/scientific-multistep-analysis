---
name: scientific-multistep-analysis
description: Auditable multi-step scientific data analysis Skill for tabular datasets and SQLite databases. Orchestrates raw input SHA-256 snapshotting, output_contract discovery, read-only SQLite schema/type/FK auditing, declarative rule-prioritized cleaning with zero silent row loss, assumption-verified statistical testing with sensitivity analysis and multiple-testing correction, anti-distortion publication plotting, single-source-of-truth report number backfill, and mechanical contract validation.
---

# Scientific Multi-Step Data Analysis Skill

## 1. Purpose, Scope & Boundaries

Use this Skill whenever a scientific task requires transforming raw tabular files (CSV/TSV/JSON/Excel/Parquet), data dictionaries, and/or SQLite databases into an **auditable, reproducible, contract-compliant analysis package** (`/app/output/result.json`, `report.md`, cleaned tables, verified PNG figures, audit logs, and `reproduce.sh`).

- **Best fit**: End-to-end research data pipelines involving messy real-world tables, SQLite multi-table queries, group comparisons, correlation/regression modeling, diagnostic plotting, and strict evidence-backed reporting.
- **Not applicable / boundaries**: Does not replace specialized wet-lab causal design, deep-learning GPU training pipelines, proprietary closed-source statistical software, or live external web database scraping. When PDFs, images, or optional libraries are absent or unreadable, report the exact gap honestly rather than fabricating values.

## 2. Environment & Path Resolution

At evaluation time, this Skill is installed at `/skills/weekly-skill` (or resolve dynamically if run elsewhere):

```bash
SKILL_DIR="${SKILL_DIR:-/skills/weekly-skill}"
[ -d "$SKILL_DIR/scripts" ] || SKILL_DIR="$(cd "$(dirname "$0")" && pwd)"
WORK_DIR="${WORK_DIR:-/app/work}"
OUT_DIR="${OUT_DIR:-/app/output}"
INPUT_DIR="${INPUT_DIR:-/input}"
mkdir -p "$WORK_DIR" "$OUT_DIR"
```

- **Dependencies**: Python 3.9+ stdlib (`sqlite3`, `json`, `csv`, `hashlib`, `math`) + standard scientific Python (`numpy`, `pandas`, `scipy`, `matplotlib`). Zero dependency on `seaborn`, `statsmodels`, or external APIs.
- **Never mutate `/input`**: All raw inputs and SQLite databases are strictly read-only. Write scratch artifacts under `/app/work` and final deliverables under `/app/output`.

## 3. Non-Negotiable Audit & Truthfulness Guardrails

1. **Actual files are the sole source of truth**: Read `/input/case.json`, `task.md`, data dictionaries, and raw files directly. Never cite memorized textbook values for well-known datasets (variants such as Bezdek Iris vs. classic UCI Iris, or duplicate rows in Concrete/Iris, differ in real files).
2. **Never silently drop or mutate data**: Every rename, unit conversion, type-coercion failure, duplicate decision, missing-value action, and outlier flag MUST be declared in `cleaning_rules.json` and logged in `cleaning_audit_log.json` and `anomaly_register.json`.
3. **Retain by default**. Unless instructed otherwise, use `flag_only` with `--sensitivity-masks`. Keep `primary.*` and `sensitivity.*` separate. Never overwrite conflicting metrics.
4. **Verify assumptions and grain**. Before aggregating SQLite data, check the declared sample unit for JOIN fan-out. For group comparisons check independence, within-group normality (Shapiro-Wilk / D'Agostino-Pearson) and variance homogeneity (median-centered Levene / Brown-Forsythe). Give the test rationale, effect size, direction, 95% CI and sensitivity results where available. For pairwise comparisons report Holm-Bonferroni + BH-FDR. Do not interpret rounded zero as an exact p-value.
5. **Bind key numbers to evidence**. Use `{{metric_id}}` or explicit `<!-- metric:ID=VALUE -->` assertions. Free-text scans are advisory. Never describe zero checks as verification. Optionally verify against raw records in Stage 4. Match each question in `$WORK_DIR/question_index.json` to evidence or an explicit `unanswerable_reason` in `result.json`.
6. **Budget discipline (64 requests / 900 seconds)**: Save an honest early checkpoint after Stage 0 (target ≤6 requests / 120s for intake & `question_index.json`, ≤24 requests / 420s for usable first draft, ≥44 requests / 650s verify-only, finish before 56 requests / 800s). Reserve time for one validation pass and at most one targeted repair and recheck.

## 4. Six-Stage Execution Playbook

### Stage 0 — Intake Discovery, Raw Snapshotting & Early Checkpoint

Run immediately on Turn 1 to hash all raw inputs, profile every CSV/SQLite file, extract `case_id` and every required `output_contract` field from `/input/case.json`, and write an initial `status: "in_progress"` checkpoint:

```bash
python3 "$SKILL_DIR/scripts/intake_discover.py" \
  --input-dir "$INPUT_DIR" --work-dir "$WORK_DIR" --output-dir "$OUT_DIR"
```

Inspect `$WORK_DIR/intake_manifest.json`, `/input/case.json`, `/input/task.md`, and any data dictionary files before writing rules or SQL.

### Stage 1b — Read-Only SQLite Schema Audit & Query Execution (When `.db`/`.sqlite`/`.sqlite3` Exists)

Opens SQLite strictly with `?mode=ro` and `PRAGMA query_only=ON`, rejects write/DDL SQL, checks `typeof(col)` storage classes (catching TEXT tokens hidden inside REAL/INTEGER columns!) and `PRAGMA foreign_key_check`:

```bash
python3 "$SKILL_DIR/scripts/sqlite_audit.py" \
  --db "$INPUT_DIR/<database.db>" \
  --out-dir "$OUT_DIR" \
  --export-table "<table_name>" \
  --queries-json "$WORK_DIR/queries.json"
```

Use the actual table and column names. Omit `--export-table` if unnecessary. For JOINs use `--queries-json` with an array like this in `$WORK_DIR/queries.json`.

```json
[{"name":"parent","question_id":"Q1","sample_unit_col":"sample_id","sql":"SELECT s.sample_id, s.y, COUNT(r.reading_id) AS n_reads FROM samples s LEFT JOIN readings r ON r.sample_id=s.sample_id GROUP BY s.sample_id,s.y"}]
```

`sample_unit_col` is the unique, non-null output column at the intended grain, **inside the query object**. Select it explicitly. For detail rows use the child key. Without it no fan-out test runs. Check nulls separately. If `sqlite_join_fanout_duplicate_weighting` appears, aggregate children first for parent-level inference. Use `$OUT_DIR/query_parent.csv` as Stage 1 input for this example.

Review `$OUT_DIR/sqlite_audit.json` for `sqlite_text_in_numeric_column`, `sqlite_foreign_key_violation`, `empty_sqlite_table`, or `sqlite_query_failure` anomalies.

### Stage 1 — Declarative Schema Alignment & Auditable Cleaning

Create `$WORK_DIR/cleaning_rules.json` (start from `$SKILL_DIR/templates/cleaning_rules.template.json`; see `references/cleaning_rules_schema.md` for all fields) aligned to the case's data dictionary and task constraints, then run:

```bash
python3 "$SKILL_DIR/scripts/clean_and_audit.py" \
  --input "<raw_csv_or_exported_table.csv>" \
  --out-dir "$OUT_DIR" \
  --rules "$WORK_DIR/cleaning_rules.json"
```

If the data dictionary defines global missing codes, add `"missing_codes": [-999, "ND"]` to `cleaning_rules.json`. These extend the built-in tokens across all columns by exact text match after trimming whitespace. Zero remains valid unless explicitly listed.

Outputs under `$OUT_DIR/`: `cleaned_data.csv`, `cleaning_audit_log.json`, `schema_mapping.json`, `sensitivity_masks.json`, `anomaly_register.json`.

### Stage 2 — Assumption-Checked Statistical Analysis & Sensitivity Reruns

```bash
python3 "$SKILL_DIR/scripts/stat_analyze.py" \
  --input "$OUT_DIR/cleaned_data.csv" \
  --out-dir "$OUT_DIR" \
  --group-col "<group_col>" \
  --targets "<col1,col2,...>" \
  --regression-target "<y_col>" \
  --predictors "<x1,x2,...>" \
  --sensitivity-masks "$OUT_DIR/sensitivity_masks.json"
```

- Read the flat `metrics` map. Default primary output keeps short aliases such as `stats.n_rows` and `desc.y.mean`. `primary.n` counts input rows. Check target-specific `n` and `n_used`. Group and post-hoc indices start at 0 in sorted group order and list order respectively. Check labels before citing them.
- Automatic mask reruns write `sensitivity.*` only for nonempty exclusions. For a separate filtered run use `--namespace sensitivity --out-name stats_sensitivity.json` and add that file to Stage 4.
- Omit `--group-col` or `--regression-target` if not applicable to the case; add `--cat-pair colA:colB` for contingency tests (`Chi-square` with expected-count check + `Fisher exact` + `Cramer's V`).
- If the case requires domain-specific custom models (e.g., PCA, clustering, nonlinear fits, subgroup filters), run a clean deterministic script in `$WORK_DIR/` and emit a JSON file containing a flat `"metrics": {...}` dict so Stage 4 backfills and reconciles those numbers too!
- Write p-values as JSON numbers. For custom suffixes use `p_fdr_bh` for `p_bh`, `p_adj` for `p_value_adj`, `p_adjusted` or `padj`, and `p` for `pval` or `p-value`. Stage 4 recognizes these aliases and finite decimal strings while retaining source IDs and raw values. Keep q-values and inequalities distinct.
- Name physical quantities explicitly, e.g. `sensor.pressure_raw`. The exact qualified name `sensor.P_raw` is reserved for raw pressure, including under a namespace. For a sensor test use `sensor.welch_p_raw`. Bind each key number to its own metric ID, especially when tests share the same value.

### Stage 3 — Anti-Distortion Publication Figures & Mechanical Image Verification

Choose chart types matching the analytical question (see `references/visualization_standards.md`):

```bash
# Group comparison (boxplot + deterministic jittered points + n + primary test subtitle)
python3 "$SKILL_DIR/scripts/plot_builder.py" \
  --chart-type group_compare --input "$OUT_DIR/cleaned_data.csv" \
  --x "<group_col>" --y "<target_col>" --y-unit "<unit>" \
  --stats-json "$OUT_DIR/stats_results.json" \
  --manifest "$OUT_DIR/figures_manifest.json" \
  --out "$OUT_DIR/fig_group_compare.png"

# Regression + residual diagnostic (2-panel)
python3 "$SKILL_DIR/scripts/plot_builder.py" \
  --chart-type scatter_reg --input "$OUT_DIR/cleaned_data.csv" \
  --x "<x_col>" --y "<y_col>" \
  --manifest "$OUT_DIR/figures_manifest.json" \
  --out "$OUT_DIR/fig_scatter_reg.png"

# Correlation heatmap & cleaning row-retention audit bar chart (strict zero baseline)
python3 "$SKILL_DIR/scripts/plot_builder.py" \
  --chart-type corr_heatmap --input "$OUT_DIR/cleaned_data.csv" \
  --corr-method spearman --manifest "$OUT_DIR/figures_manifest.json" \
  --out "$OUT_DIR/fig_corr_heatmap.png"

python3 "$SKILL_DIR/scripts/plot_builder.py" \
  --chart-type audit_flow --audit-json "$OUT_DIR/cleaning_audit_log.json" \
  --manifest "$OUT_DIR/figures_manifest.json" \
  --out "$OUT_DIR/fig_audit_flow.png"
```

Verify every figure has `"valid": true` and `"non_blank": true` in `$OUT_DIR/figures_manifest.json`. If editable Office/slide/diagram outputs are requested, render real PDF/PNG previews for visual inspection.

### Stage 4 — SSOT Report Backfill, Contract Validation & Reproducibility Script

1. Draft `$WORK_DIR/report_case.template.md` starting from `$SKILL_DIR/templates/report.template.md`, embedding exact `{{metric_id}}` tokens from `cleaning_audit_log.json`, `stats_results.json`, `sqlite_audit.json`, and any custom metrics JSON.
2. Assemble `$OUT_DIR/result.json` containing:
   - Exact `case_id` from `/input/case.json`
   - **Every required field** from `output_contract` in `/input/case.json`
   - Honest `status` (`"complete"` or `"partial"` with explicit `limits`), `sources`, `anomalies`, `uncertainty`, `change_records`, `key_metrics`, and `artifacts` (all paths pointing to real existing files under `/app/output`)
3. Record exact replay commands as a JSON string array in `$WORK_DIR/commands.json`. Load `clean.*` from the cleaning log and statistics from the stats file. For SQL metrics add `--metrics-json "$OUT_DIR/sqlite_audit.json"`. Repeat `--metrics-json` for each other source. Never cite a key excluded due to conflicting values.

```bash
python3 "$SKILL_DIR/scripts/report_and_validate.py" \
  --metrics-json "$OUT_DIR/cleaning_audit_log.json" \
  --metrics-json "$OUT_DIR/stats_results.json" \
  --report-template "$WORK_DIR/report_case.template.md" \
  --report-out "$OUT_DIR/report.md" \
  --result-json "$OUT_DIR/result.json" \
  --case-json "$INPUT_DIR/case.json" \
  --output-dir "$OUT_DIR" \
  --commands-json "$WORK_DIR/commands.json" \
  --raw-snapshots "$WORK_DIR/raw_snapshots.json" \
  --reproduce-out "$OUT_DIR/reproduce.sh"
```

Optional independent check for unchanged row grain and units. Add `--raw-verify-spec "$WORK_DIR/raw.json"` to that command. Example `raw.json` for a numeric column `y` with no exclusions or conversions, using actual paths and IDs at runtime.

```json
{"source_type":"csv","csv_path":"/input/data.csv","target_col":"y","n_metric_id":"primary.n","mean_metric_id":"primary.desc.y.mean"}
```

For SQL use `"source_type":"sqlite"`, `db_path` and read-only `sql` instead of `csv_path`. Return one row per declared `sample_unit_col`. To check an edited report use `--reconcile-report "$OUT_DIR/report.md"` in place of both render flags.

**Stop rule**. Only hard contract errors block completion. On exit 2 read `validation_report.json`, make at most one targeted repair, then recheck once. If errors remain, preserve partial work and disclose the limits. Record unresolved warnings in `uncertainty` and stop. Do not retry for warnings. Exit 0 alone does not verify every statement.

## 5. Exception Handling & Reference Index

Load these focused references on demand when encountering special cases:
- `references/workflow_contract.md` — `/input`/`/app/work`/`/app/output` contract, `output_contract` parsing, checkpointing
- `references/cleaning_rules_schema.md` — Full `cleaning_rules.json` schema, rule priority, anomaly taxonomy
- `references/statistical_decision_guide.md` — Exact decision matrix for assumptions, primary/sensitivity tests, effect sizes, FDR/Holm corrections
- `references/visualization_standards.md` — Chart selection matrix and anti-distortion checklist
- `references/failure_recovery_playbook.md` — Deterministic handling of empty tables, missing columns, encoding errors, SQLite errors, zero-variance/div-by-zero, and budget exhaustion
- `examples/minimal_case/` — Self-contained synthetic illustrative example (`README.md`, `case.json`, `lab_catalyst_raw.csv`, `lab_experiments.sql`, `expected_sample_output.json`)
- `scripts/self_check.py` — Run `python3 "$SKILL_DIR/scripts/self_check.py"` to verify all 13 end-to-end and fault-injection checks
