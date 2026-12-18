# Runtime Workflow Contract & Budget Discipline

## 1. Runtime Directory Layout

When executed by the platform harness (DeepSeek Harness under Harbor):

- **Skill installation root**: `/skills/weekly-skill` (resolve dynamically via `SKILL_DIR` if invoked elsewhere).
- **Read-only original inputs**: `/input/case.json`, `/input/task.md` (or `./task.md`), plus all topic-specific tabular files, SQLite databases, data dictionaries, or PDFs under `/input/`.
- **Scratch & intermediate workspace**: `/app/work` (store `intake_manifest.json`, `raw_snapshots.json`, `cleaning_rules.json`, SQL drafts, intermediate tables, and diagnostic logs here).
- **Final deliverables**: `/app/output` (store `result.json`, `report.md`, `cleaned_data.csv`, `cleaning_audit_log.json`, `schema_mapping.json`, `anomaly_register.json`, `stats_results.json`, `sqlite_audit.json`, `figures_manifest.json`, PNG/PDF figures, `backfill_manifest.json`, `validation_report.json`, and `reproduce.sh` here).

## 2. Hard Truthfulness & Anti-Fabrication Rules

1. **Read actual files first**: Never infer schema, row counts, units, or statistical properties from dataset names or domain labels. Known benchmarks exist in multiple variants (e.g., original UCI Iris vs. Bezdek Iris differ in two rows; snapshots may contain exact duplicate rows or extra columns).
2. **Never mutate raw inputs**: Treat `/input/**` as immutable. Always open SQLite databases with `?mode=ro` and `PRAGMA query_only = ON`.
3. **Never fabricate missing software state or data**: If a PDF, column, table, or optional library is absent or unreadable, mark the affected analysis as `partial` or `skipped` with exact error text and row/column evidence.
4. **Never invent benchmark scores**: Do not claim unverified baseline gains or scores inside case outputs.

## 3. Parsing `output_contract` from `/input/case.json`

`scripts/intake_discover.py` automatically extracts:
- `case_id` (required in `/app/output/result.json` with exact string match)
- All required fields from `output_contract` (supports flat field maps, JSON Schema `properties`/`required`, and field-name arrays)

Before finishing, `scripts/report_and_validate.py --result-json /app/output/result.json --case-json /input/case.json` mechanically enforces:
- Strict RFC 8259 JSON (zero bare `NaN` or `Infinity` literals)
- Exact `case_id` match
- Required fields present (null values are flagged as warnings under `partial`, errors otherwise) and no `in_progress` checkpoint
- No unresolved placeholders. Explicit numeric conflicts in inline metrics, backfill records or optional raw checks block completion.

Review warnings for missing provenance or files, unverified prose, zero checks and result metric drift. Record unresolved warnings in `uncertainty`.

## 4. Execution Budget Discipline (64 Model Requests / 900 Seconds)

- **Turn 1**: Run `intake_discover.py` (immediately writes an honest `status: "in_progress"` checkpoint `result.json` + hashes all raw inputs). Read `intake_manifest.json`, `/input/task.md`, and any data dictionary.
- **Turns 2–3**: If SQLite DBs exist, run `sqlite_audit.py`. Write declarative `/app/work/cleaning_rules.json` and run `clean_and_audit.py`.
- **Turns 4–6**: Run `stat_analyze.py` (with `--sensitivity-masks`) and any task-specific custom Python computations (saving custom metrics into a JSON file with a flat `metrics` dict so Stage 4 can backfill & reconcile them!).
- **Turns 7–8**: Run `plot_builder.py` for required visual figures (each PNG is mechanically verified non-blank). If editable Office/slide/diagram outputs are requested, render real PDF/PNG previews for inspection.
- **Turns 9–11**: Draft case report template using `{{metric_id}}`, assemble `/app/output/result.json`, and run `report_and_validate.py` once. Only hard errors warrant a targeted repair and a single recheck. Stop after that.
- **Checkpoint rule**: If approaching 75% of time or request budget, immediately update `/app/output/result.json` with `status: "partial"`, honest `limits`, and all verified artifacts completed so far, then iterate incrementally.
