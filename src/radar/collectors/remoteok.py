"""RemoteOK public JSON API.

Terms: every job shown must link back to its Remote OK URL and name Remote OK as
the source. The digest always prints ``lead.url`` (a remoteok.com link) and the
source name, which satisfies that.
"""

from __future__ import annotations

import json

from radar.collectors.base import Collector
from radar.config import RemoteOKSource
from radar.http import Fetcher
from radar.models import RatePeriod, RawLead
from radar.text import html_to_text, parse_datetime


class RemoteOKCollector(Collector):
    type = "remoteok"

    def __init__(self, cfg: RemoteOKSource, fetcher: Fetcher) -> None:
        super().__init__(cfg.name, fetcher)
        self._cfg = cfg

    @property
    def url(self) -> str:
        return self._cfg.url

    def parse(self, payload: bytes) -> list[RawLead]:
        data = json.loads(payload)
        if not isinstance(data, list):
            raise ValueError("RemoteOK: expected a JSON array")
        leads: list[RawLead] = []
        for item in data:
            # The first element is the legal notice, not a job.
            if not isinstance(item, dict) or not item.get("position"):
                continue
            salary_min = float(item.get("salary_min") or 0) or None
            salary_max = float(item.get("salary_max") or 0) or None
            has_salary = salary_min is not None or salary_max is not None
            leads.append(
                RawLead(
                    source=self.name,
                    title=str(item["position"]).strip(),
                    company=(str(item.get("company") or "").strip() or None),
                    url=item.get("url") or None,
                    posted_at=parse_datetime(item.get("date")),
                    text=html_to_text(str(item.get("description") or "")),
                    tags=tuple(str(t) for t in item.get("tags") or ()),
                    location=(str(item.get("location") or "").strip() or None),
                    salary_min=salary_min,
                    salary_max=salary_max,
                    salary_currency="USD" if has_salary else None,
                    salary_period=RatePeriod.YEAR if has_salary else None,
                    remote_hint=True,
                )
            )
        return leads
