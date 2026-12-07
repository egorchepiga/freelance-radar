"""SQLite store: migrations, WAL, statuses, funnel."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from radar.models import CriterionScore, DropReason, Lead, LeadStatus, Score
from radar.store import LeadNotFoundError, Store

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _lead(n: int, *, source: str = "remoteok", dropped: bool = False) -> Lead:
    return Lead(
        id=f"{n:02d}" + "a" * 62,
        source=source,
        title=f"Platform Engineer {n}",
        company="Example Co",
        url=f"https://jobs.example.com/{n}",
        drop_reason=DropReason.OFF_TOPIC if dropped else None,
    )


def _score(lead: Lead) -> Score:
    return Score(
        lead_id=lead.id,
        total=50.0,
        breakdown={"rate": CriterionScore(points=20, max_points=40, note="≈ 52 €/h")},
    )


def test_schema_and_pragmas(tmp_path: Path) -> None:
    with Store(tmp_path / "r.db") as store:
        assert store.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10_000
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master")}
        assert {"leads", "scores", "status_history", "runs", "llm_cache"} <= tables
    with Store(tmp_path / "r.db") as again:  # re-opening does not re-run migrations
        assert again.conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_save_is_idempotent_and_updates_last_seen(tmp_path: Path) -> None:
    lead = _lead(1)
    with Store(tmp_path / "r.db") as store:
        run1 = store.start_run(NOW)
        store.save_leads(
            run1, [(lead, "example co|platform engineer 1")], {lead.id: _score(lead)}, NOW
        )
        later = NOW + timedelta(days=1)
        run2 = store.start_run(later)
        store.save_leads(run2, [(lead, "example co|platform engineer 1")], {}, later)
        row = store.conn.execute(
            "SELECT first_seen_at, last_seen_at, first_run_id FROM leads"
        ).fetchone()
        assert (row["first_run_id"], row["first_seen_at"]) == (run1, NOW.isoformat())
        assert row["last_seen_at"] == later.isoformat()
        ids, keys = store.known_identities()
        assert ids == {lead.id} and keys == {"example co|platform engineer 1"}


def test_status_by_prefix_and_funnel(tmp_path: Path) -> None:
    leads = [_lead(1), _lead(2), _lead(3, dropped=True), _lead(4, source="habr")]
    with Store(tmp_path / "r.db") as store:
        run_id = store.start_run(NOW)
        store.save_leads(run_id, [(lead, lead.title) for lead in leads], {}, NOW)
        store.set_status(leads[0].id[:8], LeadStatus.APPLIED, NOW)
        store.set_status(leads[0].id[:8], LeadStatus.INTERVIEW, NOW)
        store.set_status(leads[1].id[:8], LeadStatus.SKIPPED, NOW)

        funnel = store.funnel(7, NOW + timedelta(hours=1))
        assert funnel["remoteok"] == {
            "collected": 3,
            "passed": 2,
            "applied": 1,
            "interview": 1,
            "won": 0,
        }
        assert funnel["habr"]["collected"] == 1
        assert store.funnel(7, NOW + timedelta(days=8)) == {}


@pytest.mark.parametrize(
    ("prefix", "message"),
    [("01aa", "at least 6"), ("ffffff", "no lead"), ("0aaaaa", "no lead")],
)
def test_status_errors(tmp_path: Path, prefix: str, message: str) -> None:
    with Store(tmp_path / "r.db") as store:
        run_id = store.start_run(NOW)
        store.save_leads(run_id, [(_lead(1), "k")], {}, NOW)
        with pytest.raises(LeadNotFoundError, match=message):
            store.set_status(prefix, LeadStatus.WON, NOW)


def test_ambiguous_prefix(tmp_path: Path) -> None:
    a, b = _lead(1), _lead(1).model_copy(update={"id": "01" + "a" * 61 + "b"})
    with Store(tmp_path / "r.db") as store:
        run_id = store.start_run(NOW)
        store.save_leads(run_id, [(a, "k1"), (b, "k2")], {}, NOW)
        with pytest.raises(LeadNotFoundError, match="ambiguous"):
            store.set_status("01aaaaaa", LeadStatus.WON, NOW)


def test_read_only_store_cannot_write(tmp_path: Path) -> None:
    Store(tmp_path / "r.db").close()
    with (
        Store(tmp_path / "r.db", read_only=True) as store,
        pytest.raises(Exception, match="readonly"),
    ):
        store.start_run(NOW)
