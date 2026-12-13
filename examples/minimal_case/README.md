# Minimal Invocation Example (`example-catalyst-001`)

> **Example Notice**: All files in this directory are **synthetic illustrative examples** designed to demonstrate the Skill's CLI interface, audit logs, SQLite safety checks, statistical assumption checks, and SSOT report reconciliation. They do **not** represent formal benchmark test cases or official evaluation results.

## What Intentional Data Traps Are Included?

1. `lab_catalyst_raw.csv` (25 data rows):
   - Trailing whitespace in header (`"Catalyst Type "`)
   - One exact duplicate row (`R08`, appearing twice)
   - One explicit missing token (`N/A` in `R12` `Yield_pct`)
   - One non-numeric string in a numeric column (`approx_82` in `R14` `Yield_pct`)
   - One high extreme value (`98.5` in `R24` `Yield_pct` inside `Cat_C`)
2. `lab_experiments.sql` (materialized into SQLite at runtime):
   - One TEXT value (`'approx_82'`) stored inside a `REAL`-declared column (`yield_pct`) — caught by SQLite `typeof()` auditing
   - One orphan foreign key (`batch_id = 'B_ORPHAN'`) — caught by `PRAGMA foreign_key_check`

## Quick Invocation

Run the full automated verification (which runs this minimal example end-to-end plus 10 edge-case fault-injection tests in a temporary directory):

```bash
python3 scripts/self_check.py
```

Or invoke each stage manually (setting `SKILL_DIR` to the root of this Skill):

```bash
WORK=/tmp/example_work
OUT=/tmp/example_out
mkdir -p "$WORK" "$OUT"

# Stage 0: Intake & raw SHA-256 snapshotting
python3 "$SKILL_DIR/scripts/intake_discover.py" \
  --input-dir "$SKILL_DIR/examples/minimal_case" \
  --work-dir "$WORK" --output-dir "$OUT"

# Stage 1: Declarative cleaning & audit
python3 "$SKILL_DIR/scripts/clean_and_audit.py" \
  --input "$SKILL_DIR/examples/minimal_case/lab_catalyst_raw.csv" \
  --out-dir "$OUT"

# Stage 2: Assumption-checked statistics & sensitivity checks
python3 "$SKILL_DIR/scripts/stat_analyze.py" \
  --input "$OUT/cleaned_data.csv" --out-dir "$OUT" \
  --group-col "Catalyst Type" --targets "Yield_pct" \
  --regression-target "Yield_pct" --predictors "Temp_C,pressure_bar" \
  --sensitivity-masks "$OUT/sensitivity_masks.json"

# Stage 3: Anti-distortion publication charts
python3 "$SKILL_DIR/scripts/plot_builder.py" \
  --chart-type group_compare --input "$OUT/cleaned_data.csv" \
  --x "Catalyst Type" --y "Yield_pct" --stats-json "$OUT/stats_results.json" \
  --out "$OUT/fig_group_compare.png"

# Stage 4: SSOT report backfill & contract validation
python3 "$SKILL_DIR/scripts/report_and_validate.py" \
  --metrics-json "$OUT/cleaning_audit_log.json" \
  --metrics-json "$OUT/stats_results.json" \
  --report-template "$SKILL_DIR/templates/report.template.md" \
  --report-out "$OUT/report.md"
```

See `expected_sample_output.json` for an illustrative `result.json` output (marked as example).
