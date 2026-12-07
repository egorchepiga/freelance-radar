"""We Work Remotely category RSS feed (items are titled ``Company: Position``)."""

from __future__ import annotations

import calendar
import re
from datetime import UTC, datetime
from typing import Any

import feedparser

from radar.collectors.base import Collector
from radar.config import RssSource
from radar.http import Fetcher
from radar.models import RawLead, canonical_url
from radar.text import html_to_text, parse_datetime

_SKILL_SPLIT = re.compile(r",\s*(?:and\s+)?|\s+and\s+")


def entry_datetime(entry: Any) -> datetime | None:
    """Published date of a feedparser entry as an aware UTC datetime."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime.fromtimestamp(calendar.timegm(parsed), tz=UTC)
    return parse_datetime(entry.get("published"))


class WeWorkRemotelyCollector(Collector):
    type = "wwr"

    def __init__(self, cfg: RssSource, fetcher: Fetcher) -> None:
        super().__init__(cfg.name, fetcher)
        self._cfg = cfg

    @property
    def url(self) -> str:
        return self._cfg.url

    def parse(self, payload: bytes) -> list[RawLead]:
        feed = feedparser.parse(payload)
        if feed.get("bozo") and not feed.entries:
            raise ValueError(f"WWR: unreadable feed ({feed.get('bozo_exception')!r})")
        leads: list[RawLead] = []
        for entry in feed.entries:
            raw_title = str(entry.get("title") or "").strip()
            if not raw_title:
                continue
            company, _, title = raw_title.partition(": ")
            if not title:
                company, title = "", raw_title
            skills = str(entry.get("skills") or "")
            region = str(entry.get("region") or "").strip()
            link = entry.get("link")
            leads.append(
                RawLead(
                    source=self.name,
                    title=title.strip(),
                    company=company.strip() or None,
                    url=canonical_url(link) if link else None,
                    posted_at=entry_datetime(entry),
                    text=html_to_text(str(entry.get("summary") or "")),
                    tags=tuple(s.strip() for s in _SKILL_SPLIT.split(skills) if s.strip()),
                    location=region or None,
                    employment_hint=str(entry.get("type") or "").strip() or None,
                    remote_hint=True,
                )
            )
        return leads
