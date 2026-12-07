-- freelance-radar schema v2: LLM extraction cache (one row per lead id)

CREATE TABLE llm_cache (
    lead_id         TEXT    PRIMARY KEY,
    model           TEXT    NOT NULL,
    extraction      TEXT    NOT NULL,               -- JSON: radar.llm.Extraction
    tokens_in       INTEGER NOT NULL DEFAULT 0,
    tokens_out      INTEGER NOT NULL DEFAULT 0,
    cost_usd        REAL    NOT NULL DEFAULT 0,
    created_at      TEXT    NOT NULL
);
CREATE INDEX llm_cache_created ON llm_cache(created_at);
