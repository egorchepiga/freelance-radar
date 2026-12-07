"""Deterministic 0-100 score with a per-criterion breakdown.

Each criterion returns points on its own scale (from config) plus a short note,
then gets scaled to its weight. With the default config the scales equal the
weights, so the breakdown reads directly: rate 40, stack 30, format 15,
freshness 10, client 5.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from radar.config import ScoringConfig
from radar.models import CriterionScore, Employment, Lead, RatePeriod, Score
from radar.text import find_keywords


def _linear(value: float, low: float, high: float) -> float:
    if high <= low:
        return 1.0 if value >= high else 0.0
    return min(1.0, max(0.0, (value - low) / (high - low)))


class Scorer:
    def __init__(self, cfg: ScoringConfig, *, now: datetime) -> None:
        self.cfg = cfg
        self.now = now
        self._tiers = {
            "strong": {e.split("|")[0].strip() for e in cfg.stack.strong},
            "medium": {e.split("|")[0].strip() for e in cfg.stack.medium},
            "weak": {e.split("|")[0].strip() for e in cfg.stack.weak},
        }

    # Each criterion returns (fraction 0..1 of its weight, note).

    def rate(self, lead: Lead) -> tuple[float, str]:
        r = self.cfg.rate
        full = self.cfg.weights.rate
        if lead.rate_period is RatePeriod.FIXED:
            if lead.fixed_eur is None:
                return r.unknown_points / full, "fixed price, amount unknown"
            frac = _linear(lead.fixed_eur, r.fixed_floor_eur, r.fixed_ceiling_eur)
            return frac, f"fixed ≈ {lead.fixed_eur:.0f} €"
        if lead.eur_per_hour is None:
            return r.unknown_points / full, "rate unknown"
        frac = _linear(lead.eur_per_hour, r.floor, r.ceiling)
        return frac, f"≈ {lead.eur_per_hour:.0f} €/h"

    def stack(self, lead: Lead) -> tuple[float, str]:
        s = self.cfg.stack
        hits = {tier: [k for k in lead.stack if k in names] for tier, names in self._tiers.items()}
        points = (
            len(hits["strong"]) * s.strong_points
            + len(hits["medium"]) * s.medium_points
            + len(hits["weak"]) * s.weak_points
        )
        frac = min(1.0, points / self.cfg.weights.stack)
        shown = hits["strong"] + hits["medium"] + hits["weak"]
        if not shown:
            return 0.0, "no stack match"
        if not hits["strong"] and not hits["medium"]:
            return frac, f"cloud only: {', '.join(shown)}"
        return frac, ", ".join(shown[:5])

    def format(self, lead: Lead) -> tuple[float, str]:
        f = self.cfg.format
        full = self.cfg.weights.format
        kinds = set(lead.employment)
        flexible = kinds & {Employment.PART_TIME, Employment.CONTRACT, Employment.RETAINER}
        if flexible:
            label = "/".join(sorted(k.value.replace("_", "-") for k in flexible))
            hours = lead.hours_per_week
            if hours is None or hours <= f.max_part_time_hours:
                suffix = f", {hours:.0f} h/wk" if hours else ""
                return f.part_time / full, f"{label}{suffix}"
            return f.part_time_over_hours / full, f"{label}, {hours:.0f} h/wk"
        if Employment.PROJECT in kinds or lead.rate_period is RatePeriod.FIXED:
            return f.project / full, "project / fixed"
        if Employment.FULL_TIME in kinds:
            return f.full_time / full, "full-time"
        return f.unknown / full, "format unknown"

    def freshness(self, lead: Lead) -> tuple[float, str]:
        f = self.cfg.freshness
        full = self.cfg.weights.freshness
        if lead.posted_at is None:
            return f.unknown / full, "date unknown"
        age = self.now - lead.posted_at
        hours = max(0.0, age.total_seconds() / 3600)
        if age < timedelta(hours=24):
            return f.within_24h / full, f"{hours:.0f} h old"
        if age < timedelta(hours=48):
            return f.within_48h / full, f"{hours:.0f} h old"
        return f.older / full, f"{hours / 24:.0f} d old"

    def client(self, lead: Lead) -> tuple[float, str]:
        c = self.cfg.client
        full = self.cfg.weights.client
        points = 0.0
        notes: list[str] = []
        if lead.company and not find_keywords(lead.company, c.anonymous_names):
            points += c.named_company
            notes.append("named")
        if lead.verified:
            points += c.verified
            notes.append("verified")
        if len(lead.raw_text) >= c.concrete_scope_min_chars:
            points += c.concrete_scope
            notes.append("detailed")
        return min(1.0, points / full), ", ".join(notes) or "anonymous, thin"

    def score(self, lead: Lead) -> Score:
        weights = self.cfg.weights
        parts = {
            "rate": (self.rate(lead), weights.rate),
            "stack": (self.stack(lead), weights.stack),
            "format": (self.format(lead), weights.format),
            "freshness": (self.freshness(lead), weights.freshness),
            "client": (self.client(lead), weights.client),
        }
        # Clamp: config points above a (lowered) weight must not push the total past 100.
        breakdown = {
            name: CriterionScore(
                points=round(min(1.0, max(0.0, frac)) * weight, 1), max_points=weight, note=note
            )
            for name, ((frac, note), weight) in parts.items()
        }
        total = round(sum(c.points for c in breakdown.values()), 1)
        return Score(lead_id=lead.id, total=total, breakdown=breakdown)
