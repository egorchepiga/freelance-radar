"""cryptojobslist official RSS feed.

The category pages sit behind a Cloudflare challenge for non-browser clients; we
do not work around that. The feed is the supported way in, with two limits:

* it mixes every category, so most items are dropped later as ``off_topic``;
* items carry no publication date, so ``posted_at`` stays empty and the store's
  first-seen time is what tells new from old.

The company comes from ``dc:creator``, the location from ``media:location`` and
the tags from the "Tags:" line at the top of each description.
"""

from __future__ import annotations

import re

import feedparser
from selectolax.lexbor import LexborHTMLParser

from radar.collectors.base import Collector
from radar.config import CryptoJobsListSource
from radar.http import Fetcher
from radar.models import RawLead
from radar.text import html_to_text

_TAG_NOISE = re.compile(r"^(?:Web3|Blockchain|Cryptocurrency|Crypto)\s+|\s+Jobs$", re.IGNORECASE)


def _tags(description: str) -> tuple[str, ...]:
    """Link texts of the leading "Tags:" paragraph, without the SEO prefix/suffix."""
    doc = LexborHTMLParser(description)
    for paragraph in doc.css("p"):
        if paragraph.text(strip=True).startswith("Tags:"):
            names = (_TAG_NOISE.sub("", a.text(strip=True)).strip() for a in paragraph.css("a"))
            return tuple(n for n in names if n and n.lower() != "jobs")
    return ()


class CryptoJobsListCollector(Collector):
    type = "cryptojobslist"

    def __init__(self, cfg: CryptoJobsListSource, fetcher: Fetcher) -> None:
        super().__init__(cfg.name, fetcher)
        self._cfg = cfg

    @property
    def url(self) -> str:
        return self._cfg.url

    def parse(self, payload: bytes) -> list[RawLead]:
        feed = feedparser.parse(payload)
        if feed.get("bozo") and not feed.entries:
            raise ValueError(f"cryptojobslist: unreadable feed ({feed.get('bozo_exception')!r})")
        leads: list[RawLead] = []
        for entry in feed.entries:
            title = str(entry.get("title") or "").strip()
            if not title:
                continue
            description = str(entry.get("summary") or "")
            tags = _tags(description)
            location = str(entry.get("media_location") or "").strip()
            is_remote = any(t.lower() == "remote" for t in tags) or location.lower() == "remote"
            leads.append(
                RawLead(
                    source=self.name,
                    title=title,
                    company=str(entry.get("author") or "").strip() or None,
                    url=entry.get("link") or None,
                    posted_at=None,
                    text=html_to_text(description),
                    tags=tags,
                    location=location or None,
                    remote_hint=True if is_remote else None,
                )
            )
        return leads
