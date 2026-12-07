-- freelance-radar schema v1

CREATE TABLE runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    collected       INTEGER NOT NULL DEFAULT 0,
    passed          INTEGER NOT NULL DEFAULT 0,
    dropped         INTEGER NOT NULL DEFAULT 0,
    source_stats    TEXT    NOT NULL DEFAULT '{}',  -- JSON: {source: {"count": n, "error": str|null}}
    llm_tokens_in   INTEGER NOT NULL DEFAULT 0,
    llm_tokens_out  INTEGER NOT NULL DEFAULT 0,
    llm_cost_usd    REAL    NOT NULL DEFAULT 0
);

CREATE TABLE leads (
    id              TEXT PRIMARY KEY,               -- sha256 of canonical URL
    dedupe_key      TEXT NOT NULL,                  -- normalized company|title
    source          TEXT NOT NULL,
    title           TEXT NOT NULL,
    company         TEXT,
    url             TEXT,
    posted_at       TEXT,
    first_seen_at   TEXT NOT NULL,
    last_seen_at    TEXT NOT NULL,
    first_run_id    INTEGER NOT NULL REFERENCES runs(id),
    drop_reason     TEXT,
    drop_detail     TEXT,
    status          TEXT NOT NULL DEFAULT 'new',
    data            TEXT NOT NULL                   -- full normalized Lead as JSON
);
CREATE INDEX leads_dedupe_key ON leads(dedupe_key);
CREATE INDEX leads_first_seen ON leads(first_seen_at);

CREATE TABLE scores (
    lead_id         TEXT    NOT NULL REFERENCES leads(id),
    run_id          INTEGER NOT NULL REFERENCES runs(id),
    total           REAL    NOT NULL,
    breakdown       TEXT    NOT NULL,               -- JSON: {criterion: {points, max_points, note}}
    PRIMARY KEY (lead_id, run_id)
);

CREATE TABLE status_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_id         TEXT NOT NULL REFERENCES leads(id),
    status          TEXT NOT NULL,
    changed_at      TEXT NOT NULL,
    note            TEXT
);
CREATE INDEX status_history_lead ON status_history(lead_id);
