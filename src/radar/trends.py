"""Weekly block: skills clients asked for that are not in your stack.

Counted over the leads of the last ``trends.days`` days that were real
opportunities (not duplicates, not off-topic, not sanctioned). A skill counts once
per lead. Matching uses the configured vocabulary plus whatever the LLM step
listed in ``llm_stack``; anything in the scoring stack (strong and medium, every
alias) or in ``trends.ignore`` is yours and left out.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from radar.config import Config
from radar.models import DropReason, Lead
from radar.text import find_keywords

# Leads that say nothing about the market for this kind of work.
IGNORED_DROPS = frozenset(
    {DropReason.DUPLICATE, DropReason.OFF_TOPIC, DropReason.RUB_PAYMENT, DropReason.RU_ENTITY}
)


@dataclass(frozen=True)
class Trend:
    skill: str
    count: int


def is_trend_day(now: datetime, cfg: Config) -> bool:
    return now.astimezone(ZoneInfo(cfg.timezone)).weekday() == cfg.trends.weekday


def window_start(now: datetime, cfg: Config) -> datetime:
    return now - timedelta(days=cfg.trends.days)


def _mine(cfg: Config) -> set[str]:
    stack = cfg.scoring.stack
    aliases = [a for entry in (*stack.strong, *stack.medium) for a in entry.split("|")]
    return {a.strip().lower() for a in (*aliases, *cfg.trends.ignore) if a.strip()}


def missing_skills(leads: Iterable[Lead], cfg: Config) -> list[Trend]:
    vocabulary = cfg.trends.vocabulary
    canonical = {v.lower(): v for v in vocabulary}
    mine = _mine(cfg)
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    for lead in leads:
        if lead.id in seen or lead.drop_reason in IGNORED_DROPS:
            continue
        seen.add(lead.id)
        text = "\n".join([lead.title, lead.raw_text])
        skills = set(find_keywords(text, vocabulary))
        skills |= {canonical.get(s.lower(), s) for s in lead.llm_stack}
        counts.update(s for s in skills if s.lower() not in mine)
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].lower()))
    return [Trend(skill, n) for skill, n in ranked[: cfg.trends.top_n]]
