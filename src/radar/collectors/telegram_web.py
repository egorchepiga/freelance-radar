"""Public Telegram channels through the web preview at ``https://t.me/s/<channel>``.

Only public channels with the preview enabled are readable this way; private
channels need an MTProto client and are out of scope for this collector.
"""

from __future__ import annotations

import re

from selectolax.lexbor import LexborHTMLParser

from radar.collectors.base import Collector
from radar.config import TelegramWebSource
from radar.http import Fetcher
from radar.models import RawLead
from radar.text import html_to_text, parse_datetime

_FIELD = r"^\s*(?:{names})\s*[:：]\s*(?P<value>.+?)\s*$"
_TITLE_FIELD = re.compile(
    _FIELD.format(names="Вакансия|Позиция|Должность|Роль|Position|Role|Vacancy|Title"),
    re.IGNORECASE | re.MULTILINE,
)
_COMPANY_FIELD = re.compile(_FIELD.format(names="Компания|Company"), re.IGNORECASE | re.MULTILINE)
# Lines that identify the person who posted, not the job. Never kept.
_PERSONAL_LINE = re.compile(
    r"^\s*(?:Публикатор|Обсуждение|Контакт\w*|Contact\w*|Telegram|TG|HR)\s*[:：].*$",
    re.IGNORECASE | re.MULTILINE,
)
_HASHTAG_LINE = re.compile(r"^(?:\s*#\S+\s*)+$")
_GREETING = re.compile(r"^(?:привет|hello|hi|всем привет)\W*$", re.IGNORECASE)


def _guess_title(text: str) -> str:
    if match := _TITLE_FIELD.search(text):
        return match.group("value")
    for line in text.splitlines():
        line = line.strip()
        if line and not _HASHTAG_LINE.match(line) and not _GREETING.match(line):
            return line[:120]
    return ""


class TelegramWebCollector(Collector):
    type = "telegram_web"

    def __init__(self, cfg: TelegramWebSource, fetcher: Fetcher) -> None:
        super().__init__(cfg.name, fetcher)
        self._cfg = cfg

    @property
    def url(self) -> str:
        return f"https://t.me/s/{self._cfg.channel}"

    def parse(self, payload: bytes) -> list[RawLead]:
        doc = LexborHTMLParser(payload.decode("utf-8", errors="replace"))
        required = (self._cfg.require_hashtag or "").lower()
        messages = doc.css("div.tgme_widget_message[data-post]")
        if not messages:
            raise ValueError(f"t.me/s/{self._cfg.channel}: no messages, preview disabled?")
        leads: list[RawLead] = []
        for message in messages:
            body = message.css_first(".tgme_widget_message_text")
            if body is None:
                continue
            text = _PERSONAL_LINE.sub("", html_to_text(body.html or "")).strip()
            if required and required not in text.lower():
                continue
            title = _guess_title(text)
            if not title:
                continue
            company_match = _COMPANY_FIELD.search(text)
            company = company_match.group("value") if company_match else None
            if company is None and " | " in title:
                # "Senior SRE | Example Corp" is a common headline format.
                title, _, company = (part.strip() for part in title.rpartition(" | "))
            time_node = message.css_first("time[datetime]")
            post = message.attributes.get("data-post") or ""
            leads.append(
                RawLead(
                    source=self.name,
                    title=title,
                    company=company or None,
                    url=f"https://t.me/{post}" if post else None,
                    posted_at=parse_datetime(
                        time_node.attributes.get("datetime") if time_node is not None else None
                    ),
                    text=text,
                    tags=tuple(re.findall(r"#(\w+)", text)),
                )
            )
        return leads
