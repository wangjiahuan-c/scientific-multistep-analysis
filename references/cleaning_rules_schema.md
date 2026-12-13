# Declarative Cleaning Rules Specification (`cleaning_rules.json`)

All Stage 1 transformations executed by `scripts/clean_and_audit.py` follow a fixed, auditable priority order so that documented rules and actual execution can never diverge.

## Fixed Execution Priority Order

1. **`1_schema_alignment`**: Strip header whitespace (default `true`), apply explicit `column_rename`, optionally normalize names to `snake_case`, disambiguate duplicate headers, verify `required_columns`, standardize missing tokens (`""`, `"NA"`, `"N/A"`, `"null"`, `"?"`, `"-"`, etc.) to `NaN`.
2. **`2_type_coercion_and_units`**: Coerce declared/inferred `numeric_columns` cell-by-cell while logging EVERY failed cell (`raw_row_id`, `raw_value`) in `anomaly_register.json` (zero silent coercion). Apply linear `unit_conversions` (`new = old * factor + offset`) and update `schema_mapping.json`.
3. **`3_duplicate_handling`**: Evaluate exact or key-based duplicates BEFORE missing imputation or outlier detection so duplicates never distort medians, means, or IQR bounds!
   - `flag_only` *(default — safest when duplicates might be genuine replicate measurements!)*
   - `drop_exact_keep_first` / `drop_exact_keep_last`
   - `drop_key_keep_first` / `drop_key_keep_last` (uses `key_columns`)
4. **`4_missing_value_handling`**: Apply global `missing_policy.default` or per-column `missing_policy.columns[col]`:
   - `flag_only` *(default — retain `NaN` and handle pairwise/complete-case explicitly in Stage 2)*
   - `drop_row`
   - `impute_median` / `impute_mean` / `impute_mode`
   - `{"strategy": "impute_group_median", "group_by": "<col>"}`
   - `{"strategy": "impute_constant", "value": <val>}`
5. **`5_domain_and_outlier_audit`**:
   - Check `domain_checks` (`min`, `max`, `allowed_values`) and log every out-of-range row ID.
   - Flag statistical outliers via `outlier_method` (`"iqr"` with `k=1.5` default, `"mad"` with `|mod_z| > 3.5`, or `"zscore"` with `|z| > 3.0`).
   - `outlier_action`: `"flag_only"` *(default — NEVER silently delete outliers without domain justification!)*, `"winsorize"`, or `"drop_row"`.
   - Always emits `sensitivity_masks.json` so Stage 2 automatically compares conclusions with vs. without flagged outliers and exact duplicates.

## Anomaly Taxonomy (`anomaly_register.json`)

Every issue is recorded with `category`, `severity` (`info`/`warning`/`error`), `source`, `column`, `affected_count`, `sample_affected_rows`, `action_taken`, and `needs_human_review`:
- **Data quality**: `missing_values`, `type_coercion_failure`, `exact_duplicate_rows`, `domain_constraint_violation`, `statistical_outlier`, `constant_or_empty_column`, `possible_headerless_csv`.
- **Schema / IO**: `empty_table`, `missing_required_columns`, `column_name_whitespace`, `duplicate_column_name`, `intake_read_failure`.
- **SQLite**: `sqlite_mixed_storage_type`, `sqlite_text_in_numeric_column`, `sqlite_foreign_key_violation`, `sqlite_duplicate_pk`, `sqlite_write_blocked`, `sqlite_query_failure`.
