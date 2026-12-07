"""Telegram bot, buttons, per-lead messages and the weekly skills block. No network."""

from __future__ import annotations

import json
import re
from collections.abc import Coroutine
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from telegram.ext import CallbackQueryHandler, CommandHandler

from radar.bot import BotService, build_application, on_button, on_stats
from radar.cli import EXIT_OK, main
from radar.config import Config, HttpConfig, TelegramConfig, load_config
from radar.digest import render_telegram_messages, render_text
from radar.http import PoliteClient
from radar.models import Lead, LeadStatus
from radar.notify.buttons import (
    STATUS_BUTTONS,
    TelegramMessage,
    callback_data,
    keyboard,
    parse_callback,
)
from radar.notify.telegram import TelegramNotifier
from radar.pipeline import RunResult, run, weekly_trends
from radar.store import Store
from radar.trends import is_trend_day, missing_skills

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
CONFIG = ROOT / "config.example.yaml"
OWNER = 1000001
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _cfg(db: Path, **telegram: Any) -> Config:
    cfg = load_config(CONFIG, env={})
    tg = TelegramConfig.model_validate(
        {"enabled": True, "chat_id": str(OWNER), "token": "123456:TEST-NOT-REAL"} | telegram
    )
    return cfg.model_copy(update={"database": db, "telegram": tg})


@pytest.fixture
def stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Config, RunResult]:
    monkeypatch.chdir(tmp_path)
    cfg = _cfg(tmp_path / "radar.db")
    return cfg, run(cfg, fixtures=FIXTURES)


# --- buttons --------------------------------------------------------------------------


def test_callback_data_round_trip_and_size() -> None:
    lead_id = "ab" * 32
    for status, _ in STATUS_BUTTONS:
        data = callback_data(status, lead_id)
        assert len(data.encode()) <= 64
        assert parse_callback(data) == (status, lead_id[:16])


@pytest.mark.parametrize(
    "data", ["", "st", "st:won", "st:won:abc", "st:nope:abcdef12", "xx:won:abcdef12"]
)
def test_foreign_callback_data_is_rejected(data: str) -> None:
    assert parse_callback(data) is None


def test_keyboard_marks_current_status() -> None:
    rows = keyboard("c" * 64, LeadStatus.APPLIED)
    assert [len(r) for r in rows] == [3, 2]
    labels = [b["text"] for row in rows for b in row]
    assert sum(label.startswith("●") for label in labels) == 1
    assert any(label.startswith("● 📨") for label in labels)


# --- digest messages and delivery -----------------------------------------------------


def test_one_message_per_top_lead_with_buttons(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    messages = render_telegram_messages(result, cfg)
    assert messages[0].keyboard is None and "Sources" in messages[0].text
    leads = messages[1:]
    assert len(leads) == min(cfg.digest.top_n, len(result.scored))
    for message, item in zip(leads, result.scored, strict=False):
        assert message.keyboard == keyboard(item.lead.id)
        assert item.lead.short_id in message.text and len(message.text) <= 4096
        assert "<script" not in message.text


def test_without_buttons_the_digest_is_unchanged(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    plain = cfg.model_copy(update={"telegram": cfg.telegram.model_copy(update={"buttons": False})})
    assert all(m.keyboard is None for m in render_telegram_messages(result, plain))


def test_notifier_sends_inline_keyboard() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {}})

    client = PoliteClient(
        HttpConfig(), transport=httpx.MockTransport(handler), sleep=lambda _: None
    )
    cfg = TelegramConfig(enabled=True, token=SecretStr("1:x"), chat_id=str(OWNER))
    rows = keyboard("d" * 64)
    TelegramNotifier(cfg, client).send([TelegramMessage("hi", rows), "plain"])
    assert sent[0]["reply_markup"] == {"inline_keyboard": rows}
    assert "reply_markup" not in sent[1]


# --- bot service ----------------------------------------------------------------------


def _service(cfg: Config) -> BotService:
    return BotService(cfg, clock=lambda: NOW)


def test_draft_button_sets_status_and_returns_draft(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    lead = result.scored[0].lead
    out = _service(cfg).press(callback_data(LeadStatus.DRAFT, lead.id))
    assert out.draft is not None and out.draft.endswith("George")
    assert out.keyboard == keyboard(lead.id, LeadStatus.DRAFT)
    with Store(cfg.database) as store:
        assert store.status_of(lead.id) is LeadStatus.DRAFT
        note = store.conn.execute(
            "SELECT note FROM status_history WHERE lead_id = ?", (lead.id,)
        ).fetchone()["note"]
        assert note == "telegram"


def test_status_buttons_feed_the_funnel(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    service = _service(cfg)
    lead = result.scored[0].lead
    for status in (LeadStatus.APPLIED, LeadStatus.INTERVIEW, LeadStatus.WON):
        out = service.press(callback_data(status, lead.id))
        assert out.draft is None and status.value in out.toast
    stats = service.stats()
    assert "Last 7 days" in stats and "Last 30 days" in stats
    total = re.search(r"^total\s+(.+)$", stats, flags=re.M)
    assert total is not None
    assert re.findall(r"\d+", total.group(1))[2:] == ["1", "1", "1"]


def test_unknown_lead_and_garbage(stored: tuple[Config, RunResult]) -> None:
    cfg, _ = stored
    service = _service(cfg)
    assert service.press("st:won:ffffffffffffffff").keyboard is None
    assert service.press("garbage").toast == "Unknown button"


def test_owner_only(stored: tuple[Config, RunResult]) -> None:
    service = _service(stored[0])
    assert service.is_owner(OWNER)
    assert not service.is_owner(OWNER + 1) and not service.is_owner(None)


def test_draft_command_and_trends(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    service = _service(cfg)
    assert service.draft(result.scored[0].lead.short_id).startswith("<pre>")
    assert "no lead" in service.draft("ffffff")
    assert "What clients ask for" in service.trends()


def test_service_requires_chat_id(tmp_path: Path) -> None:
    cfg = load_config(CONFIG, env={})
    with pytest.raises(ValueError, match="CHAT_ID"):
        BotService(cfg)


# --- python-telegram-bot wiring -------------------------------------------------------


def test_application_handlers_are_restricted_to_the_owner(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "r.db")
    app = build_application(cfg, _service(cfg))
    handlers = [h for group in app.handlers.values() for h in group]
    commands = [h for h in handlers if isinstance(h, CommandHandler)]
    assert {c for h in commands for c in h.commands} == {
        "start",
        "help",
        "stats",
        "trends",
        "draft",
    }
    for h in commands:
        assert OWNER in getattr(h.filters, "chat_ids", set())
    assert sum(isinstance(h, CallbackQueryHandler) for h in handlers) == 1


@pytest.fixture(autouse=True)
def _inline_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run ``asyncio.to_thread`` work inline: no event loop, so no loopback sockets."""

    async def direct(fn: Any, /, *args: Any) -> Any:
        return fn(*args)

    monkeypatch.setattr("radar.bot.asyncio.to_thread", direct)


def drive(coro: Coroutine[Any, Any, None]) -> None:
    """Run a handler whose awaits all complete at once (fakes, inline threads)."""
    try:
        coro.send(None)
    except StopIteration:
        return
    coro.close()
    raise AssertionError("handler suspended; the fakes should never block")


class FakeQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.answers: list[str] = []
        self.markups: list[Any] = []

    async def answer(self, text: str) -> None:
        self.answers.append(text)

    async def edit_message_reply_markup(self, markup: Any) -> None:
        self.markups.append(markup)


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_message(self, **kwargs: Any) -> None:
        self.sent.append(kwargs)


def _update(chat_id: int, query: FakeQuery | None = None, message: Any = None) -> Any:
    return SimpleNamespace(
        callback_query=query, effective_chat=SimpleNamespace(id=chat_id), effective_message=message
    )


def _context(service: BotService, bot: FakeBot) -> Any:
    return SimpleNamespace(bot_data={"service": service}, bot=bot, args=[])


def test_button_from_a_stranger_changes_nothing(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    lead = result.scored[0].lead
    query, bot = FakeQuery(callback_data(LeadStatus.WON, lead.id)), FakeBot()
    drive(on_button(_update(OWNER + 1, query), _context(_service(cfg), bot)))
    assert query.answers == [] and bot.sent == []
    with Store(cfg.database) as store:
        assert store.status_of(lead.id) is LeadStatus.NEW


def test_owner_button_answers_edits_and_sends_draft(stored: tuple[Config, RunResult]) -> None:
    cfg, result = stored
    lead = result.scored[0].lead
    query, bot = FakeQuery(callback_data(LeadStatus.DRAFT, lead.id)), FakeBot()
    drive(on_button(_update(OWNER, query), _context(_service(cfg), bot)))
    assert query.answers == [f"{lead.short_id} → draft"]
    assert len(query.markups) == 1
    assert bot.sent[0]["chat_id"] == OWNER and bot.sent[0]["text"].startswith("<pre>")


def test_stats_command_replies_in_html(stored: tuple[Config, RunResult]) -> None:
    cfg, _ = stored
    replies: list[tuple[str, dict[str, Any]]] = []

    class Message:
        async def reply_text(self, text: str, **kw: Any) -> None:
            replies.append((text, kw))

    drive(on_stats(_update(OWNER, message=Message()), _context(_service(cfg), FakeBot())))
    assert "<pre>" in replies[0][0] and replies[0][1]["parse_mode"] == "HTML"


# --- weekly skills block --------------------------------------------------------------


def test_missing_skills_excludes_my_stack_and_sanctioned_leads(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path / "r.db")
    leads = [
        Lead(id="1", source="s", title="SRE", raw_text="Terraform, Kubernetes, Kafka, Go"),
        Lead(
            id="2",
            source="s",
            title="DevOps",
            raw_text="Kafka and Rust",
            llm_stack=["Nomad", "k8s"],
        ),
        Lead(id="3", source="s", title="RU", raw_text="Kafka", drop_reason="rub_payment"),
        Lead(id="1", source="s", title="SRE", raw_text="Kafka"),  # same lead again
    ]
    trends = {t.skill: t.count for t in missing_skills(leads, cfg)}
    assert trends["Kafka"] == 2
    assert {"Go", "Rust", "Nomad"} <= set(trends)
    assert "Terraform" not in trends and "Kubernetes" not in trends  # in scoring.stack


def test_friday_digest_has_the_block(
    stored: tuple[Config, RunResult], capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, result = stored
    friday = datetime(2026, 12, 11, 6, 30, tzinfo=UTC)  # 08:30 in Athens
    assert is_trend_day(friday, cfg) and not is_trend_day(NOW, cfg)
    result.trends = weekly_trends(cfg, result)
    assert result.trends
    assert "WHAT CLIENTS ASK FOR" in render_text(result, cfg)
    assert "What clients ask for" in render_telegram_messages(result, cfg)[0].text


def test_cli_trends_flag_and_draft_command(
    stored: tuple[Config, RunResult],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, result = stored
    monkeypatch.setenv("RADAR_DB_PATH", str(cfg.database))
    code = main(["-c", str(CONFIG), "run", "--dry-run", "--fixtures", str(FIXTURES), "--trends"])
    assert code == EXIT_OK and "WHAT CLIENTS ASK FOR" in capsys.readouterr().out
    assert main(["-c", str(CONFIG), "draft", result.scored[0].lead.short_id]) == EXIT_OK
    assert capsys.readouterr().out.strip().endswith("George")


def test_cli_bot_without_credentials_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RADAR_TELEGRAM_CHAT_ID", raising=False)
    assert main(["-c", str(CONFIG), "bot"]) != EXIT_OK
