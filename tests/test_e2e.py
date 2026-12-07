"""End to end through the CLI on saved fixtures: no network, no real database."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from radar.cli import EXIT_ALL_SOURCES_FAILED, EXIT_OK, main
from radar.config import load_config
from radar.models import DropReason, LeadStatus
from radar.pipeline import run
from radar.store import Store

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
CONFIG = ROOT / "config.example.yaml"


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "radar.db"
    monkeypatch.setenv("RADAR_DB_PATH", str(db))
    monkeypatch.delenv("RADAR_TELEGRAM_TOKEN", raising=False)
    monkeypatch.delenv("RADAR_TELEGRAM_CHAT_ID", raising=False)
    monkeypatch.chdir(tmp_path)  # fx cache and any stray files land in tmp
    return db


def test_dry_run_prints_sorted_digest_with_breakdown_and_drops(
    capsys: pytest.CaptureFixture[str], _isolated_env: Path
) -> None:
    code = main(["-c", str(CONFIG), "run", "--dry-run", "--fixtures", str(FIXTURES)])
    out = capsys.readouterr().out
    assert code == EXIT_OK

    scores = [float(s) for s in re.findall(r"^\s*\d+\. \[\s*(\d+)\]", out, flags=re.M)]
    assert len(scores) == 10
    assert scores == sorted(scores, reverse=True)

    assert "DRY RUN" in out
    assert "rate 40.0/40" in out and "stack " in out and "fresh " in out and "client " in out
    for reason in (
        "duplicate",
        "rub_payment",
        "ru_entity",
        "not_remote",
        "full_time_only",
        "off_topic",
        "below_floor",
    ):
        assert reason in out
    assert "domain example-company.ru" in out
    flags = {
        f.value
        for item in run(load_config(CONFIG), dry_run=True, fixtures=FIXTURES).scored
        for f in item.lead.flags
    }
    assert {"telco_conflict", "oncall_24_7", "crypto_unclear_entity"} <= flags
    # A negated sanctions marker ("кроме РФ/РБ") must not drop the lead.
    assert "SRE / DevOps — Lakeside Fintech" in out
    # Personal data from the Telegram post never reaches the digest.
    assert "Test Publisher" not in out and "@example_hr" not in out
    assert out.count("✓") == 7
    assert not _isolated_env.exists(), "dry run must not create the database"


def test_failed_source_goes_to_footer(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    manifest = (FIXTURES / "manifest.yaml").read_text(encoding="utf-8")
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    for f in FIXTURES.iterdir():
        if f.is_file():
            (fixtures / f.name).write_bytes(f.read_bytes())
    (fixtures / "manifest.yaml").write_text(
        manifest.replace("  habr: habr.rss\n", ""), encoding="utf-8"
    )
    (fixtures / "web3career.html").write_text("<html>layout changed</html>", encoding="utf-8")

    code = main(["-c", str(CONFIG), "run", "--dry-run", "--fixtures", str(fixtures)])
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert re.search(r"✗ habr\s+FAILED: FetchError: no fixture", out)
    assert re.search(r"✗ web3career\s+FAILED: ValueError: web3.career: no job rows", out)
    assert "✓ remoteok" in out
    assert "TOP 9" in out


def test_all_sources_failed_exit_code(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    fixtures = tmp_path / "empty"
    fixtures.mkdir()
    (fixtures / "manifest.yaml").write_text(
        "captured_at: '2026-12-07T09:00:00+00:00'\nfx: missing.xml\nsources: {}\n",
        encoding="utf-8",
    )
    code = main(["-c", str(CONFIG), "run", "--dry-run", "--fixtures", str(fixtures)])
    assert code == EXIT_ALL_SOURCES_FAILED
    assert "No leads passed the filters." in capsys.readouterr().out


def test_real_run_persists_and_second_run_sees_duplicates(_isolated_env: Path) -> None:
    cfg = load_config(CONFIG)
    first = run(cfg, fixtures=FIXTURES)
    assert first.run_id == 1 and _isolated_env.exists()
    passed = len(first.scored)

    second = run(cfg, fixtures=FIXTURES)
    assert second.run_id == 2
    assert second.scored == []
    assert {lead.drop_reason for lead in second.dropped} == {DropReason.DUPLICATE}

    with Store(_isolated_env) as store:
        funnel = store.funnel(30, first.now)
        assert sum(stage["passed"] for stage in funnel.values()) == passed
        top = first.scored[0].lead
        store.set_status(top.short_id, LeadStatus.APPLIED, first.now)
        assert store.funnel(30, first.now)[top.source]["applied"] == 1


def test_status_and_stats_commands(capsys: pytest.CaptureFixture[str]) -> None:
    cfg = load_config(CONFIG)
    result = run(cfg, fixtures=FIXTURES)
    lead = result.scored[0].lead

    assert main(["-c", str(CONFIG), "status", lead.short_id, "interview"]) == EXIT_OK
    assert f"{lead.short_id} -> interview" in capsys.readouterr().out

    assert main(["-c", str(CONFIG), "status", "abc", "won"]) != EXIT_OK

    assert main(["-c", str(CONFIG), "stats", "--days", "36500"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "collected" in out and "interview" in out
    total = next(line for line in out.splitlines() if line.strip().startswith("total"))
    assert total.split()[1:] == [
        str(result.collected),
        str(len(result.scored)),
        "1",
        "1",
        "0",
    ]
