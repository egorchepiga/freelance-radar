"""web3.career listing page (HTML fallback: no RSS, the API needs a personal token).

Each job is a ``tr.table_row`` with id, link, title, company, date and salary.
The same page carries one ``JobPosting`` JSON-LD block per job, in the same order,
with the full title, description, employment type and structured salary. Rows and
JSON-LD are paired by position and only merged when the company names agree.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urljoin

from selectolax.lexbor import LexborHTMLParser, LexborNode

from radar.collectors.base import Collector
from radar.config import Web3CareerSource
from radar.http import Fetcher
from radar.models import RatePeriod, RawLead
from radar.text import html_to_text, parse_datetime

_UNITS = {
    "HOUR": RatePeriod.HOUR,
    "DAY": RatePeriod.DAY,
    "MONTH": RatePeriod.MONTH,
    "YEAR": RatePeriod.YEAR,
}


def _text(node: LexborNode | None) -> str:
    return node.text(strip=True) if node is not None else ""


def _job_postings(doc: LexborHTMLParser) -> list[dict[str, Any]]:
    postings: list[dict[str, Any]] = []
    for script in doc.css('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.text())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "JobPosting":
            postings.append(data)
    return postings


class Web3CareerCollector(Collector):
    type = "web3career"

    def __init__(self, cfg: Web3CareerSource, fetcher: Fetcher) -> None:
        super().__init__(cfg.name, fetcher)
        self._cfg = cfg

    @property
    def url(self) -> str:
        return self._cfg.url

    def parse(self, payload: bytes) -> list[RawLead]:
        doc = LexborHTMLParser(payload.decode("utf-8", errors="replace"))
        rows = [r for r in doc.css("tr.table_row") if r.attributes.get("data-jobid")]
        postings = _job_postings(doc)
        if not rows and not postings:
            raise ValueError("web3.career: no job rows found, page layout changed?")
        leads: list[RawLead] = []
        for index, row in enumerate(rows):
            link = row.css_first("a[href]")
            title = _text(row.css_first("h2"))
            company = _text(row.css_first("h3"))
            if link is None or not title:
                continue
            time_node = row.css_first("time")
            location = _text(row.css_first(".job-location-mobile")).replace("📍", "").strip()
            tags = tuple(_text(a) for a in row.css(".my-badge a") if _text(a))
            fields: dict[str, Any] = {
                "source": self.name,
                "title": title,
                "company": company or None,
                "url": urljoin(self.url, link.attributes.get("href") or ""),
                "posted_at": parse_datetime(
                    time_node.attributes.get("datetime") if time_node is not None else None
                ),
                "text": _text(row.css_first(".text-salary")),
                "tags": tags,
                "location": location or None,
                "remote_hint": True if location.lower() == "remote" else None,
            }
            posting = postings[index] if index < len(postings) else None
            org = (posting or {}).get("hiringOrganization") or {}
            if posting and str(org.get("name", "")).strip().lower() == company.lower():
                fields.update(self._from_posting(posting, fields["text"]))
            leads.append(RawLead(**fields))
        return leads

    @staticmethod
    def _from_posting(posting: dict[str, Any], salary_text: str) -> dict[str, Any]:
        extra: dict[str, Any] = {
            "title": str(posting.get("title") or "").strip(),
            "text": "\n".join(
                p for p in (salary_text, html_to_text(str(posting.get("description") or ""))) if p
            ),
            "employment_hint": str(posting.get("employmentType") or "") or None,
        }
        if not extra["title"]:
            del extra["title"]
        if posted := parse_datetime(posting.get("datePosted")):
            extra["posted_at"] = posted
        if posting.get("jobLocationType") == "TELECOMMUTE":
            extra["remote_hint"] = True
        requirement = posting.get("applicantLocationRequirements")
        if isinstance(requirement, dict) and requirement.get("name"):
            extra["location"] = str(requirement["name"]).strip()
        salary = posting.get("baseSalary") or {}
        value = salary.get("value") if isinstance(salary, dict) else None
        if isinstance(value, dict) and (value.get("minValue") or value.get("maxValue")):
            extra["salary_min"] = float(value.get("minValue") or 0) or None
            extra["salary_max"] = float(value.get("maxValue") or 0) or None
            extra["salary_currency"] = str(salary.get("currency") or "USD").upper()
            extra["salary_period"] = _UNITS.get(str(value.get("unitText") or "").upper())
        return extra
