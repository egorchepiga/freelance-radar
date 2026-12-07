"""Habr Career vacancies RSS.

Item titles look like ``Требуется «DevOps Engineer» (Город, от 200 000 до 280 000 ₽)``;
the description carries company, employment type, remote flag and skills. Most
leads here are dropped by the sanctions filters, and that is expected: the
collector exists to catch the few non-Russian companies that post on Habr.
"""

from __future__ import annotations

import re

import feedparser

from radar.collectors.base import Collector
from radar.collectors.wwr import entry_datetime
from radar.config import HabrSource
from radar.http import Fetcher
from radar.models import RawLead
from radar.text import html_to_text

_TITLE = re.compile(r"«(?P<title>.+)»\s*(?:\((?P<tail>[^)]*)\))?\s*$", re.DOTALL)
_SKILLS = re.compile(r"#([^,.#]+)")


class HabrCollector(Collector):
    type = "habr"

    def __init__(self, cfg: HabrSource, fetcher: Fetcher) -> None:
        super().__init__(cfg.name, fetcher)
        self._cfg = cfg

    @property
    def url(self) -> str:
        return self._cfg.url

    def parse(self, payload: bytes) -> list[RawLead]:
        feed = feedparser.parse(payload)
        if feed.get("bozo") and not feed.entries:
            raise ValueError(f"Habr: unreadable feed ({feed.get('bozo_exception')!r})")
        leads: list[RawLead] = []
        for entry in feed.entries:
            raw_title = str(entry.get("title") or "").strip()
            match = _TITLE.search(raw_title)
            title = match.group("title").strip() if match else raw_title
            tail = (match.group("tail") or "") if match else ""
            summary = html_to_text(str(entry.get("summary") or ""))
            if not title:
                continue
            leads.append(
                RawLead(
                    source=self.name,
                    title=title,
                    company=str(entry.get("author") or "").strip() or None,
                    url=entry.get("link") or None,
                    posted_at=entry_datetime(entry),
                    # The title tail holds city and salary; keep it for normalize.
                    text=f"{tail}\n{summary}".strip(),
                    # The tail city is the office, not a hiring restriction: leave
                    # location empty and let the text-based rules decide.
                    tags=tuple(s.strip() for s in _SKILLS.findall(summary)),
                )
            )
        return leads
