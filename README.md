# Scientific Multi-Step Data Analysis Skill (`scientific-multistep-analysis`)

A modular, auditable, pure UTF-8 Agent Skill for end-to-end scientific tabular and SQLite data analysis: **from raw files to contract-validated, zero-drift, reproducible scientific reports**.

---

## 1. Architecture Overview

```text
/input/ (read-only: case.json, task.md, CSV/TSV/JSON/Excel, SQLite DBs, data dictionaries)
   │
   ▼ Stage 0: scripts/intake_discover.py
     ├── Raw SHA-256 snapshotting (raw_snapshots.json)
     ├── Schema, encoding, delimiter, duplicate & mixed-type profiling (intake_manifest.json)
     └── Early honest checkpoint (/app/output/result.json, status="in_progress")
   │
   ▼ Stage 1b (optional): scripts/sqlite_audit.py
     ├── Strict read-only URI (?mode=ro) + PRAGMA query_only=ON + write-SQL blocker
     ├── PRAGMA table_info / foreign_key_list / foreign_key_check + typeof(col) storage audit
     └── Logged SQL query execution & CSV export (sqlite_audit.json)
   │
   ▼ Stage 1: scripts/clean_and_audit.py
     ├── Fixed-priority declarative rule engine (cleaning_rules.json)
     ├── Row-level type-coercion logging, duplicate/missing/domain/outlier auditing
     └── Outputs: cleaned_data.csv, cleaning_audit_log.json, schema_mapping.json,
         sensitivity_masks.json, anomaly_register.json
   │
   ▼ Stage 2: scripts/stat_analyze.py
     ├── Descriptive stats (95% CI, median, IQR, skewness, kurtosis) + scale-disparity check
     ├── Mandatory assumption checks: per-group Shapiro-Wilk/D'Agostino + Brown-Forsythe Levene
     ├── Primary + paired sensitivity tests (t/Welch/MWU; ANOVA/Welch-ANOVA/Kruskal-Wallis),
     │   Holm-Bonferroni & BH-FDR post-hoc, Pearson/Spearman/Kendall + FDR, OLS + VIF + BP + Cook's D
     └── Flat deterministic Metric-ID registry (stats_results.json)
   │
   ▼ Stage 3: scripts/plot_builder.py
     ├── Anti-distortion headless PNG charts (group_compare, corr_heatmap, scatter_reg, dist_grid, audit_flow)
     └── Mechanical non-blank & pixel-dimension verification (figures_manifest.json)
   │
   ▼ Stage 4: scripts/report_and_validate.py
     ├── Single-Source-of-Truth (SSOT) {{metric_id}} template backfill (backfill_manifest.json)
     ├── Reverse numeric reconciliation against computed JSON (zero number drift)
     ├── Strict RFC 8259 JSON & /input/case.json output_contract validator (validation_report.json)
     └── Standalone replay script generator (reproduce.sh)
```

---

## 2. File Inventory

| Path | Role |
|---|---|
| `SKILL.md` | Agent-facing Skill entry point with YAML frontmatter and concise 6-stage runbook |
| `SUBMISSION.md` | Competition submission overview (好任务 / 好作品 / 好效果) |
| `README.md` | Complete operator guide, dependency specs, boundaries, and maintenance info |
| `scripts/_common.py` | Shared stdlib utilities: strict JSON I/O (no `NaN`/`Infinity`), SHA-256, encoding/delimiter detection, contract parser |
| `scripts/intake_discover.py` | Stage 0 input discovery, raw snapshotting, profiling, and early checkpointing |
| `scripts/sqlite_audit.py` | Stage 1b read-only SQLite schema/type/FK auditor and query runner |
| `scripts/clean_and_audit.py` | Stage 1 declarative schema alignment, cleaning, distribution diff, and anomaly logging |
| `scripts/stat_analyze.py` | Stage 2 assumption-checked statistical engine, sensitivity reruns, and Metric-ID registry |
| `scripts/plot_builder.py` | Stage 3 anti-distortion chart builder with mechanical PNG verification |
| `scripts/report_and_validate.py` | Stage 4 SSOT report backfill, number reconciliation, contract validator, and `reproduce.sh` generator |
| `scripts/self_check.py` | 13-test automated verification & fault-injection suite |
| `references/*.md` | Progressive-disclosure reference guides (`workflow_contract`, `cleaning_rules_schema`, `statistical_decision_guide`, `visualization_standards`, `failure_recovery_playbook`) |
| `templates/*` | Starter `cleaning_rules.template.json`, `report.template.md`, `result_envelope.template.json` |
| `examples/minimal_case/*` | Self-contained synthetic illustrative example (`example-catalyst-001`) + UTF-8 SQL seed script |

---

## 3. Environment & Dependencies

- **Runtime**: Python `>= 3.9` (tested on Python 3.13 with `numpy 2.5.5`, `pandas 3.1.2`, `scipy 1.18.1`, `matplotlib 3.11.2`, `sqlite3 3.53.1`; written with compatibility guards for Python 3.9–3.13, pandas 1.5–3.x, numpy 1.24–2.x, scipy 1.10+, matplotlib 3.7+).
- **Hard third-party dependencies**: `numpy`, `pandas`, `scipy`, `matplotlib` (all standard in scientific Python containers).
- **Zero dependency on**: `seaborn`, `statsmodels`, external network APIs, or GUI display servers (`Agg` headless backend forced).
- **Optional**: `openpyxl` (for `.xlsx`), `pyarrow` (for `.parquet`).

### Install Dependencies (If Not Preinstalled)

```bash
pip install numpy pandas scipy matplotlib
```

---

## 4. Verification & Self-Check

Run the bundled 13-test end-to-end and fault-injection suite from the Skill root:

```bash
python3 scripts/self_check.py
```

The suite executes in an isolated temporary directory without modifying any Skill file and verifies:
1. Full 6-stage synthetic catalyst + SQLite pipeline (`examples/minimal_case/`)
2. Repeat-run determinism (identical cleaned CSV SHA-256 and statistical metrics across independent runs)
3. Empty 0-byte CSV handling
4. Missing required columns / missing target or group columns
5. Non-UTF-8 (`gb18030`) encoding and semicolon (`;`) delimiter sniffing
6. Mixed-type cell coercion failure logging with exact row indices
7. Constant / zero-variance column & division-by-zero protection
8. Read-only SQLite write-blocking (`DELETE` rejected), bad SQL capture, `typeof()` mismatch, and `PRAGMA foreign_key_check`
9. Strict JSON guard (`NaN`/`Infinity` sanitized on write, rejected on validation)
10. Explicit numeric drift and missing required fields (exit code `2`)
11. Metric conflicts, order invariance, prose and zero-check warnings
12. JOIN fan-out at declared grain and independent raw counts
13. Partial delivery after a failed query

---

## 5. Applicable Scenarios & Boundaries

- **Applicable**: Scientific tabular datasets (small to medium scale, e.g. $10^1$–$10^5$ rows), relational SQLite databases, multi-group experimental comparisons, continuous correlation & linear regression, exploratory/confirmatory reporting where auditability and exact numeric provenance are mandatory.
- **Not applicable**: Distributed big-data warehouses (> RAM), deep-learning/GPU model training, time-series econometric forecasting requiring specialized ARIMA/state-space toolkits, causal DAG identification from observational data alone, or tasks requiring paid proprietary software.

---

## 6. Versioning & Maintenance

- **Schema Version**: `sci-multistep-skill/1.0.0`
- **License / Reuse**: Designed as a portable, domain-agnostic UTF-8 Skill package that any Agent harness or human researcher can drop into a workspace and run with zero personal credentials or hidden local files.
