"""Render a run as a plain-text digest (stdout) or Telegram HTML messages."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from radar.config import Config
from radar.models import DropReason, Lead, RatePeriod, ScoredLead
from radar.pipeline import RunResult

TELEGRAM_LIMIT = 4096
_PERIOD_LABEL = {
    RatePeriod.HOUR: "h",
    RatePeriod.DAY: "day",
    RatePeriod.MONTH: "mo",
    RatePeriod.YEAR: "yr",
}


def _amount(value: float) -> str:
    return f"{value / 1000:.0f}k" if value >= 10_000 else f"{value:.0f}"


def rate_label(lead: Lead) -> str:
    """'≈ 52 €/h (60–75 USD/h)', 'fixed ≈ 900 €', or 'rate n/a'."""
    if lead.rate_period is RatePeriod.FIXED and lead.fixed_eur is not None:
        return f"fixed ≈ {lead.fixed_eur:.0f} €"
    if lead.rate_min is None or lead.currency is None:
        return "rate n/a"
    original = _amount(lead.rate_min)
    if lead.rate_max and lead.rate_max != lead.rate_min:
        original += f"–{_amount(lead.rate_max)}"
    original += f" {lead.currency}"
    if lead.rate_period in _PERIOD_LABEL:
        original += f"/{_PERIOD_LABEL[lead.rate_period]}"
    if lead.eur_per_hour is None:
        return original
    if lead.currency == "EUR" and lead.rate_period is RatePeriod.HOUR:
        return f"{original.replace(' EUR/h', ' €/h')}"
    return f"≈ {lead.eur_per_hour:.0f} €/h ({original})"


def format_label(lead: Lead) -> str:
    kinds = "/".join(k.value.replace("_", "-") for k in lead.employment) or "format n/a"
    if lead.hours_per_week:
        kinds += f", {lead.hours_per_week:.0f} h/wk"
    return kinds


def remote_label(lead: Lead) -> str:
    if lead.remote is None:
        return "remote?"
    label = "remote" if lead.remote else "on-site"
    if lead.location_restrictions:
        label += f" ({', '.join(lead.location_restrictions)})"
    return label


@dataclass(frozen=True)
class DropGroup:
    reason: DropReason
    count: int
    examples: list[Lead]


def drop_groups(dropped: list[Lead], examples: int) -> list[DropGroup]:
    counts = Counter(lead.drop_reason for lead in dropped if lead.drop_reason)
    groups = []
    for reason in DropReason:
        if counts[reason]:
            leads = [lead for lead in dropped if lead.drop_reason is reason]
            shown = [] if reason is DropReason.DUPLICATE else leads[:examples]
            groups.append(DropGroup(reason, counts[reason], shown))
    return groups


def _env() -> Environment:
    env = Environment(
        loader=PackageLoader("radar", "templates"),
        autoescape=select_autoescape(enabled_extensions=("html.j2",), default=False),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )
    env.filters.update(rate=rate_label, fmt=format_label, remote=remote_label)
    return env


def _context(result: RunResult, cfg: Config) -> dict[str, object]:
    local = result.now.astimezone(ZoneInfo(cfg.timezone))
    top: list[ScoredLead] = result.scored[: cfg.digest.top_n]
    return {
        "when": local.strftime("%Y-%m-%d %H:%M"),
        "tz": cfg.timezone,
        "result": result,
        "top": top,
        "groups": drop_groups(result.dropped, cfg.digest.dropped_examples_per_reason),
    }


def render_text(result: RunResult, cfg: Config) -> str:
    return _env().get_template("digest.txt.j2").render(**_context(result, cfg))


def render_telegram(result: RunResult, cfg: Config) -> list[str]:
    """Telegram HTML, split on lead boundaries to stay under the message limit."""
    html = _env().get_template("digest.html.j2").render(**_context(result, cfg))
    messages: list[str] = []
    current = ""
    for block in html.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > TELEGRAM_LIMIT and current:
            messages.append(current)
            current = block[:TELEGRAM_LIMIT]
        else:
            current = candidate[:TELEGRAM_LIMIT]
    if current.strip():
        messages.append(current)
    return messages
