"""Example config validity, env overrides and Telegram message splitting."""

from __future__ import annotations

from pathlib import Path

import pytest

from radar.config import load_config
from radar.digest import TELEGRAM_LIMIT, render_telegram
from radar.pipeline import run

ROOT = Path(__file__).parent.parent
CONFIG = ROOT / "config.example.yaml"
FIXTURES = ROOT / "tests" / "fixtures"


def test_example_config_is_valid_and_has_no_secrets() -> None:
    cfg = load_config(CONFIG, env={})
    assert cfg.telegram.token is None and cfg.telegram.chat_id is None
    assert cfg.telegram.enabled is False and cfg.llm.enabled is False
    assert {s.name for s in cfg.sources} == {
        "gmail",
        "remoteok",
        "weworkremotely",
        "web3career",
        "cryptojobslist",
        "habr",
        "tg-devopssre-jobs",
    }
    assert sum(cfg.scoring.weights.model_dump().values()) == 100
    assert cfg.http.min_interval_s >= 2


def test_env_overrides_secrets(tmp_path: Path) -> None:
    cfg = load_config(
        CONFIG,
        env={
            "RADAR_TELEGRAM_TOKEN": "123:abc",
            "RADAR_TELEGRAM_CHAT_ID": "42",
            "RADAR_DB_PATH": str(tmp_path / "x.db"),
            "RADAR_USER_AGENT": "radar-test",
            "RADAR_FX_CACHE_PATH": str(tmp_path / "fx.json"),
        },
    )
    assert cfg.fx.cache_path == tmp_path / "fx.json"
    assert cfg.telegram.token is not None
    assert cfg.telegram.token.get_secret_value() == "123:abc"
    assert cfg.telegram.chat_id == "42"
    assert cfg.database == tmp_path / "x.db"
    assert cfg.http.user_agent == "radar-test"


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("telegram:\n  tokn: oops\n", encoding="utf-8")
    with pytest.raises(ValueError, match="tokn"):
        load_config(bad, env={})


def test_telegram_digest_is_split_and_escaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RADAR_DB_PATH", str(tmp_path / "none.db"))
    cfg = load_config(CONFIG)
    result = run(cfg, dry_run=True, fixtures=FIXTURES)
    # Make every title long and hostile to force splitting and escaping.
    for item in result.scored:
        item.lead.title = "<script>" + "Kubernetes & K3S " * 40
    messages = render_telegram(result, cfg)
    assert len(messages) > 1
    assert all(len(m) <= TELEGRAM_LIMIT for m in messages)
    joined = "\n".join(messages)
    assert "<script>" not in joined and "&lt;script&gt;" in joined
    assert "&amp;" in joined
    assert joined.count("<b>") == joined.count("</b>")


def test_symbol_keywords_match_without_spaces() -> None:
    from radar.text import find_keywords

    assert find_keywords("ЗП 280000₽ на руки", ["₽"]) == ["₽"]
    assert find_keywords("24/7 on-call", ["24/7"]) == ["24/7"]
    assert find_keywords("Kubernetes, K8s", ["K8s"]) == ["K8s"]
    assert find_keywords("cutting-edgeless", ["edge"]) == []
    assert find_keywords("Ansible-based", ["Ansible"]) == ["Ansible"]
