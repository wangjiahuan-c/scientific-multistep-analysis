# Scientific Multi-Step Data Analysis Report

> **Single-Source-of-Truth Notice**: Every metric placeholder in this template is rendered programmatically by `scripts/report_and_validate.py` directly from computed JSON stage outputs (`cleaning_audit_log.json`, `stats_results.json`, `sqlite_audit.json`) and recorded in `backfill_manifest.json`.

## 1. Executive Summary

- **Dataset Intake & Cleaning**: Raw input contained **{{clean.raw_rows}}** rows and **{{clean.raw_columns}}** columns. After executing the declared cleaning rules, **{{clean.final_rows}}** rows (**{{clean.row_retention_pct:.2f}}%** retention) and **{{clean.final_columns}}** columns entered statistical analysis (`{{clean.rows_dropped_total}}` rows dropped, `{{clean.anomaly_count}}` anomalies logged).
- **Duplicate & Outlier Accounting**: `{{clean.duplicates_dropped}}` duplicate row(s) removed by explicit rule; `{{clean.duplicates_flagged_remaining}}` extra exact duplicate row(s) and `{{clean.outliers_flagged_rows}}` row(s) with IQR/MAD/z-score outlier flags retained and evaluated via sensitivity analysis.

## 2. Schema Alignment, Data Quality & Cleaning Rules

- Exact column mapping, units, and type-coercion diagnostics are archived in `schema_mapping.json`.
- Step-by-step row-count deltas and before/after distribution shifts are archived in `cleaning_audit_log.json`.
- All detected data quality anomalies, missing values, coercion failures, and SQL diagnostics are listed in `anomaly_register.json` (no silent row dropping or unrecorded mutation).

## 3. Statistical Analysis & Assumption Verification

- Descriptive statistics (mean, SD, 95% CI, median, IQR, skewness, kurtosis) are stored in `stats_results.json`.
- Every inferential test verified normality (Shapiro-Wilk / D'Agostino-Pearson) and variance homogeneity (median-centered Levene / Brown-Forsythe) prior to selecting parametric vs. non-parametric primary tests, with paired sensitivity checks and multiple-testing corrections (Holm-Bonferroni and Benjamini-Hochberg FDR).

*(Append case-specific findings tables and narrative interpretations bound to computed metric IDs before running `report_and_validate.py`.)*

## 4. Visual Evidence & Figure Integrity

- All rendered PNG figures and their source data SHA-256 hashes, error-bar definitions, sample sizes, and mechanical non-blank verification checks are indexed in `figures_manifest.json`.

## 5. Anomalies, Uncertainty & Limitations

- Record every missing material, unexplainable outlier, violated statistical assumption, SQL query failure, or item requiring domain-expert confirmation honestly.

## 6. Reproducibility & Provenance

- Raw input SHA-256 checksums: `raw_snapshots.json`
- Replay script: `reproduce.sh`
- Contract & numeric reconciliation report: `validation_report.json`
