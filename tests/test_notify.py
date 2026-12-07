"""Telegram delivery: one chat, HTML, the token never leaks into errors."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from radar.config import HttpConfig, TelegramConfig
from radar.http import PoliteClient
from radar.notify.telegram import TelegramError, TelegramNotifier

TOKEN = "123456:TEST-TOKEN-NOT-REAL"
CHAT = "1000001"


def _notifier(handler: httpx.MockTransport) -> TelegramNotifier:
    client = PoliteClient(HttpConfig(), transport=handler, sleep=lambda _: None)
    cfg = TelegramConfig(enabled=True, token=SecretStr(TOKEN), chat_id=CHAT)
    return TelegramNotifier(cfg, client)


def test_sends_each_message_to_the_configured_chat() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/bot{TOKEN}/sendMessage"
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {}})

    assert _notifier(httpx.MockTransport(handler)).send(["<b>one</b>", "two"]) == 2
    assert [m["text"] for m in sent] == ["<b>one</b>", "two"]
    assert {m["chat_id"] for m in sent} == {CHAT}
    assert {m["parse_mode"] for m in sent} == {"HTML"}


def test_api_error_does_not_leak_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})

    with pytest.raises(TelegramError) as info:
        _notifier(httpx.MockTransport(handler)).send(["x"])
    assert "chat not found" in str(info.value)
    assert TOKEN not in str(info.value)


def test_missing_credentials() -> None:
    client = PoliteClient(HttpConfig())
    with pytest.raises(TelegramError, match="must be set"):
        TelegramNotifier(TelegramConfig(enabled=True), client)


def test_secret_is_masked_in_config_repr() -> None:
    cfg = TelegramConfig(enabled=True, token=SecretStr(TOKEN), chat_id=CHAT)
    assert TOKEN not in repr(cfg) and TOKEN not in cfg.model_dump_json()
