# Synthetic Minimal Example Task (`example-catalyst-001`)

> **Notice**: This is a self-contained synthetic illustrative example bundled with the Skill to demonstrate the full interface and workflow. It is **not** a formal evaluation case.

## Task Objectives

1. Read `data_dictionary.json`, inspect `lab_catalyst_raw.csv`, and audit the SQLite database materialized from `lab_experiments.sql`.
2. Clean the catalyst table using explicit declarative rules:
   - Strip whitespace in column headers and harmonize names (`Catalyst Type` -> `catalyst`, `Temp_C` -> `temp_c`, `Yield_pct` -> `yield_pct`, `Selectivity_pct` -> `selectivity_pct`).
   - Record all type-coercion failures, missing values, exact duplicate rows, and statistical outliers without silent deletion.
   - Deduplicate exact duplicate rows explicitly (`drop_exact_keep_first`), retain outliers with flags (`flag_only`), and run sensitivity comparisons.
3. Compare `yield_pct` across the three `catalyst` groups (`Cat_A`, `Cat_B`, `Cat_C`) after testing normality and variance homogeneity, with multiple-testing corrected pairwise post-hoc tests.
4. Fit an OLS regression predicting `yield_pct` from `temp_c` and `pressure_bar` with residual diagnostics and VIF check.
5. Generate publication-grade PNG charts (`group_compare`, `scatter_reg`, `audit_flow`) and render a reconciled `report.md` and contract-validated `result.json`.
