"""Send the digest to the owner's Telegram chat through the Bot API.

The morning run only needs ``sendMessage``, so this is a plain HTTPS call; the
interactive part (buttons, /stats) lives in ``radar.bot``. The token is part of the
URL path: it is never logged, and errors are reported without the URL.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from radar.config import TelegramConfig
from radar.http import FetchError, PoliteClient
from radar.notify.buttons import TelegramMessage

log = logging.getLogger(__name__)


class TelegramError(RuntimeError):
    pass


class TelegramNotifier:
    def __init__(self, cfg: TelegramConfig, client: PoliteClient) -> None:
        if cfg.token is None or not cfg.chat_id:
            raise TelegramError("RADAR_TELEGRAM_TOKEN and RADAR_TELEGRAM_CHAT_ID must be set")
        self._cfg = cfg
        self._client = client

    def send(self, messages: Sequence[str | TelegramMessage]) -> int:
        """Send messages in order; return how many were delivered."""
        token = self._cfg.token
        if token is None:
            raise TelegramError("RADAR_TELEGRAM_TOKEN is not set")
        url = f"{self._cfg.api_base}/bot{token.get_secret_value()}/sendMessage"
        sent = 0
        for message in messages:
            if isinstance(message, str):
                message = TelegramMessage(message)
            payload: dict[str, object] = {
                "chat_id": self._cfg.chat_id,
                "text": message.text,
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": True},
            }
            if message.keyboard:
                payload["reply_markup"] = {"inline_keyboard": message.keyboard}
            try:
                resp = self._client.post_json(url, payload)
            except FetchError as exc:
                raise TelegramError(f"Telegram unreachable: {exc}") from None
            if resp.status_code != 200:
                # The body has a description and no secrets; the URL does, so skip it.
                try:
                    description = str(resp.json().get("description", ""))
                except ValueError:
                    description = ""
                raise TelegramError(f"Telegram API {resp.status_code}: {description}")
            sent += 1
        log.info("telegram: %d message(s) sent", sent)
        return sent
