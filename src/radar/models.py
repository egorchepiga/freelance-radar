"""Domain model: raw leads from collectors and normalized, scored leads."""

from __future__ import annotations

import hashlib
from datetime import datetime
from enum import StrEnum
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field


class RatePeriod(StrEnum):
    HOUR = "hour"
    DAY = "day"
    MONTH = "month"
    YEAR = "year"
    FIXED = "fixed"


class Employment(StrEnum):
    PART_TIME = "part_time"
    CONTRACT = "contract"
    RETAINER = "retainer"
    PROJECT = "project"
    FULL_TIME = "full_time"


class DropReason(StrEnum):
    """Why a lead was removed before scoring. Order here is the order filters run in."""

    DUPLICATE = "duplicate"
    RUB_PAYMENT = "rub_payment"
    RU_ENTITY = "ru_entity"
    NOT_REMOTE = "not_remote"
    FULL_TIME_ONLY = "full_time_only"
    OFF_TOPIC = "off_topic"
    BELOW_FLOOR = "below_floor"


class Flag(StrEnum):
    """Warnings that do not drop a lead but must be visible in the digest."""

    TELCO_CONFLICT = "telco_conflict"
    ONCALL_24_7 = "oncall_24_7"
    CRYPTO_UNCLEAR_ENTITY = "crypto_unclear_entity"
    FULL_TIME_MAYBE_PT = "full_time_maybe_pt"


class LeadStatus(StrEnum):
    NEW = "new"
    DRAFT = "draft"
    APPLIED = "applied"
    INTERVIEW = "interview"
    WON = "won"
    SKIPPED = "skipped"


class RawLead(BaseModel):
    """What a collector extracted from a source, before any interpretation.

    Structured hints (salary_*, employment_hint, location) are filled only when the
    source provides them as fields; everything else is parsed from ``text`` later.
    """

    model_config = ConfigDict(frozen=True)

    source: str
    title: str
    url: str | None = None
    company: str | None = None
    posted_at: datetime | None = None
    text: str = ""
    tags: tuple[str, ...] = ()
    location: str | None = None
    employment_hint: str | None = None
    salary_min: float | None = None
    salary_max: float | None = None
    salary_currency: str | None = None
    salary_period: RatePeriod | None = None
    remote_hint: bool | None = None
    verified: bool = False


_TRACKING_PARAMS = ("utm_", "ref", "source", "fbclid", "gclid")


def canonical_url(url: str) -> str:
    """Lower-case scheme and host, drop fragment, tracking params and trailing slash."""
    parts = urlsplit(url.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith(_TRACKING_PARAMS)
    ]
    path = parts.path.rstrip("/") or "/"
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, urlencode(sorted(query)), "")
    )


def lead_id(url: str | None, *, company: str | None, title: str, source: str) -> str:
    """sha256 of the canonical URL; without a URL, of company + title + source."""
    if url:
        key = canonical_url(url)
    else:
        key = "|".join(p.strip().lower() for p in (company or "", title, source))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class Lead(BaseModel):
    """A normalized lead. ``drop_reason`` is set by filters; flags never drop."""

    id: str
    source: str
    title: str
    company: str | None = None
    url: str | None = None
    posted_at: datetime | None = None
    rate_min: float | None = None
    rate_max: float | None = None
    currency: str | None = None
    rate_period: RatePeriod | None = None
    hours_per_week: float | None = None
    eur_per_hour: float | None = None
    eur_per_hour_max: float | None = None
    fixed_eur: float | None = None
    employment: list[Employment] = Field(default_factory=list)
    remote: bool | None = None
    location_restrictions: list[str] = Field(default_factory=list)
    stack: list[str] = Field(default_factory=list)
    verified: bool = False
    raw_text: str = ""
    flags: list[Flag] = Field(default_factory=list)
    flag_details: dict[str, str] = Field(default_factory=dict)
    drop_reason: DropReason | None = None
    drop_detail: str | None = None
    # Filled by the optional LLM step (radar.llm); never used to drop a lead.
    llm_model: str | None = None
    llm_stack: list[str] = Field(default_factory=list)
    why_fit: str | None = None
    task_line: str | None = None
    question: str | None = None

    @property
    def short_id(self) -> str:
        return self.id[:8]

    @property
    def dropped(self) -> bool:
        return self.drop_reason is not None


class CriterionScore(BaseModel):
    points: float
    max_points: float
    note: str


class Score(BaseModel):
    lead_id: str
    total: float
    breakdown: dict[str, CriterionScore]


class ScoredLead(BaseModel):
    lead: Lead
    score: Score
