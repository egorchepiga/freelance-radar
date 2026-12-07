"""SQLite storage: leads, scores, status history, runs.

The database is shared between the daily CronJob and the long-running Telegram bot,
so it runs in WAL mode with a busy timeout: readers never block the writer and a
second writer waits instead of failing.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from importlib import resources
from pathlib import Path

from radar.models import Lead, LeadStatus, Score

BUSY_TIMEOUT_MS = 10_000
FUNNEL_STAGES = ("collected", "passed", "applied", "interview", "won")
_REACHED = {
    "applied": (LeadStatus.APPLIED, LeadStatus.INTERVIEW, LeadStatus.WON),
    "interview": (LeadStatus.INTERVIEW, LeadStatus.WON),
    "won": (LeadStatus.WON,),
}


class LeadNotFoundError(LookupError):
    pass


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _migrations() -> list[tuple[int, str]]:
    files = resources.files("radar.migrations")
    found = []
    for entry in files.iterdir():
        if entry.name.endswith(".sql"):
            found.append((int(entry.name.split("_", 1)[0]), entry.read_text(encoding="utf-8")))
    return sorted(found)


class Store:
    def __init__(self, path: Path, *, read_only: bool = False) -> None:
        self.path = path
        if read_only:
            uri = f"{path.resolve().as_uri()}?mode=ro"
            self.conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        self.conn.execute("PRAGMA foreign_keys=ON")
        if not read_only:
            self.migrate()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def migrate(self) -> None:
        current = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        for version, sql in _migrations():
            if version > current:
                with self.conn:
                    self.conn.executescript(sql)
                    self.conn.execute(f"PRAGMA user_version={version}")

    # --- run lifecycle ----------------------------------------------------------

    def known_identities(self) -> tuple[set[str], set[str]]:
        """Lead ids and company|title keys from all earlier runs."""
        rows = self.conn.execute("SELECT id, dedupe_key, company FROM leads").fetchall()
        return {r["id"] for r in rows}, {r["dedupe_key"] for r in rows if r["company"]}

    def start_run(self, now: datetime) -> int:
        with self.conn:
            cur = self.conn.execute("INSERT INTO runs (started_at) VALUES (?)", (_iso(now),))
        return int(cur.lastrowid or 0)

    def save_leads(
        self,
        run_id: int,
        leads: list[tuple[Lead, str]],
        scores: dict[str, Score],
        now: datetime,
    ) -> None:
        """Insert new leads (with their dedupe key); refresh last_seen_at of known ones."""
        with self.conn:
            for lead, key in leads:
                self.conn.execute(
                    """
                    INSERT INTO leads (id, dedupe_key, source, title, company, url, posted_at,
                                       first_seen_at, last_seen_at, first_run_id,
                                       drop_reason, drop_detail, data)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET last_seen_at = excluded.last_seen_at
                    """,
                    (
                        lead.id,
                        key,
                        lead.source,
                        lead.title,
                        lead.company,
                        lead.url,
                        _iso(lead.posted_at) if lead.posted_at else None,
                        _iso(now),
                        _iso(now),
                        run_id,
                        lead.drop_reason.value if lead.drop_reason else None,
                        lead.drop_detail,
                        lead.model_dump_json(),
                    ),
                )
            for score in scores.values():
                self.conn.execute(
                    "INSERT OR REPLACE INTO scores (lead_id, run_id, total, breakdown)"
                    " VALUES (?, ?, ?, ?)",
                    (
                        score.lead_id,
                        run_id,
                        score.total,
                        json.dumps({k: v.model_dump() for k, v in score.breakdown.items()}),
                    ),
                )

    def finish_run(
        self,
        run_id: int,
        *,
        now: datetime,
        collected: int,
        passed: int,
        dropped: int,
        source_stats: dict[str, dict[str, object]],
        llm_tokens_in: int = 0,
        llm_tokens_out: int = 0,
        llm_cost_usd: float = 0.0,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE runs SET finished_at = ?, collected = ?, passed = ?, dropped = ?,
                                source_stats = ?, llm_tokens_in = ?, llm_tokens_out = ?,
                                llm_cost_usd = ?
                WHERE id = ?
                """,
                (
                    _iso(now),
                    collected,
                    passed,
                    dropped,
                    json.dumps(source_stats),
                    llm_tokens_in,
                    llm_tokens_out,
                    round(llm_cost_usd, 6),
                    run_id,
                ),
            )

    # --- LLM cache ----------------------------------------------------------------

    def llm_cached(self, lead_id: str) -> tuple[str, str] | None:
        """(model, extraction JSON) stored for a lead, if any."""
        row = self.conn.execute(
            "SELECT model, extraction FROM llm_cache WHERE lead_id = ?", (lead_id,)
        ).fetchone()
        return (str(row["model"]), str(row["extraction"])) if row else None

    def llm_save(
        self,
        lead_id: str,
        *,
        model: str,
        extraction: str,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
        now: datetime,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO llm_cache
                    (lead_id, model, extraction, tokens_in, tokens_out, cost_usd, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (lead_id, model, extraction, tokens_in, tokens_out, cost_usd, _iso(now)),
            )

    def llm_tokens_since(self, since: datetime) -> int:
        """Input + output tokens spent on extractions created at or after ``since``."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(tokens_in + tokens_out), 0) AS n FROM llm_cache"
            " WHERE created_at >= ?",
            (_iso(since),),
        ).fetchone()
        return int(row["n"])

    # --- statuses ---------------------------------------------------------------

    def resolve_id(self, prefix: str) -> str:
        prefix = prefix.strip().lower()
        if len(prefix) < 6:
            raise LeadNotFoundError("use at least 6 characters of the lead id")
        rows = self.conn.execute(
            "SELECT id FROM leads WHERE id LIKE ? LIMIT 2", (prefix + "%",)
        ).fetchall()
        if not rows:
            raise LeadNotFoundError(f"no lead with id {prefix}…")
        if len(rows) > 1:
            raise LeadNotFoundError(f"id {prefix}… is ambiguous, use more characters")
        return str(rows[0]["id"])

    def set_status(
        self, prefix: str, status: LeadStatus, now: datetime, note: str | None = None
    ) -> Lead:
        lead_id = self.resolve_id(prefix)
        with self.conn:
            self.conn.execute("UPDATE leads SET status = ? WHERE id = ?", (status.value, lead_id))
            self.conn.execute(
                "INSERT INTO status_history (lead_id, status, changed_at, note)"
                " VALUES (?, ?, ?, ?)",
                (lead_id, status.value, _iso(now), note),
            )
        row = self.conn.execute("SELECT data FROM leads WHERE id = ?", (lead_id,)).fetchone()
        return Lead.model_validate_json(row["data"])

    # --- analytics --------------------------------------------------------------

    def recent_leads(self, since: datetime) -> list[Lead]:
        """Every lead first seen at or after ``since``, dropped ones included."""
        rows = self.conn.execute(
            "SELECT data FROM leads WHERE first_seen_at >= ? ORDER BY first_seen_at",
            (_iso(since),),
        ).fetchall()
        return [Lead.model_validate_json(r["data"]) for r in rows]

    def lead(self, prefix: str) -> Lead:
        """A stored lead by id or id prefix (6+ characters)."""
        lead_id = self.resolve_id(prefix)
        row = self.conn.execute("SELECT data FROM leads WHERE id = ?", (lead_id,)).fetchone()
        return Lead.model_validate_json(row["data"])

    def status_of(self, lead_id: str) -> LeadStatus:
        row = self.conn.execute("SELECT status FROM leads WHERE id = ?", (lead_id,)).fetchone()
        return LeadStatus(row["status"]) if row else LeadStatus.NEW

    def funnel(self, days: int, now: datetime) -> dict[str, dict[str, int]]:
        """collected -> passed -> applied -> interview -> won, per source, for the window."""
        since = _iso(now - timedelta(days=days))
        result: dict[str, dict[str, int]] = defaultdict(lambda: dict.fromkeys(FUNNEL_STAGES, 0))
        for row in self.conn.execute(
            """
            SELECT source, COUNT(*) AS collected,
                   SUM(CASE WHEN drop_reason IS NULL THEN 1 ELSE 0 END) AS passed
            FROM leads WHERE first_seen_at >= ? GROUP BY source
            """,
            (since,),
        ):
            result[row["source"]]["collected"] = int(row["collected"])
            result[row["source"]]["passed"] = int(row["passed"] or 0)
        for stage, statuses in _REACHED.items():
            marks = ",".join("?" * len(statuses))
            for row in self.conn.execute(
                f"""
                SELECT l.source, COUNT(DISTINCT l.id) AS n
                FROM leads l JOIN status_history h ON h.lead_id = l.id
                WHERE l.first_seen_at >= ? AND h.status IN ({marks})
                GROUP BY l.source
                """,  # noqa: S608 - only placeholders are interpolated
                (since, *[s.value for s in statuses]),
            ):
                result[row["source"]][stage] = int(row["n"])
        return dict(result)
