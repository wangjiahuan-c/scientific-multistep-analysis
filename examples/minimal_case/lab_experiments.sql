-- SYNTHETIC ILLUSTRATIVE EXAMPLE ONLY (UTF-8 SQL seed script; zero binary DB committed)
PRAGMA foreign_keys = OFF;

CREATE TABLE batches (
    batch_id TEXT PRIMARY KEY,
    catalyst TEXT NOT NULL,
    lot_date TEXT NOT NULL
);

CREATE TABLE catalyst_runs (
    run_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    temp_c REAL,
    yield_pct REAL,
    FOREIGN KEY (batch_id) REFERENCES batches(batch_id)
);

INSERT INTO batches (batch_id, catalyst, lot_date) VALUES
    ('B1', 'Cat_A', '2026-01-10'),
    ('B2', 'Cat_B', '2026-01-11'),
    ('B3', 'Cat_C', '2026-01-12');

INSERT INTO catalyst_runs (run_id, batch_id, temp_c, yield_pct) VALUES
    ('R01', 'B1', 200.0, 61.2),
    ('R02', 'B1', 210.0, 63.5),
    ('R09', 'B2', 200.0, 71.5),
    ('R14', 'B2', 250.0, 'approx_82'),
    ('R17', 'B3', 200.0, 54.0),
    ('R99', 'B_ORPHAN', 245.0, 66.0);
