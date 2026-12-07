"""Deterministic 0-100 score: each criterion, its boundaries, and the total."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from radar.config import (
    ClientScoring,
    FormatScoring,
    FreshnessScoring,
    RateScoring,
    ScoringConfig,
    StackScoring,
    Weights,
)
from radar.models import Employment, Lead, RatePeriod
from radar.score import Scorer

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
CFG = ScoringConfig(
    weights=Weights(rate=40, stack=30, format=15, freshness=10, client=5),
    rate=RateScoring(
        floor=35, ceiling=70, unknown_points=15, fixed_floor_eur=300, fixed_ceiling_eur=3000
    ),
    stack=StackScoring(
        strong=["Kubernetes|K8s", "K3S", "Rancher", "HAProxy"],
        medium=["Helm", "Ansible", "Terraform"],
        weak=["AWS", "Azure", "GCP"],
        strong_points=10,
        medium_points=4,
        weak_points=1,
    ),
    format=FormatScoring(
        max_part_time_hours=20,
        part_time=15,
        part_time_over_hours=8,
        project=10,
        full_time=3,
        unknown=5,
    ),
    freshness=FreshnessScoring(within_24h=10, within_48h=5, older=0, unknown=0),
    client=ClientScoring(
        named_company=2,
        verified=2,
        concrete_scope=1,
        concrete_scope_min_chars=600,
        anonymous_names=["confidential", "stealth", "anonymous"],
    ),
)

PT = Employment.PART_TIME
CT = Employment.CONTRACT
RT = Employment.RETAINER
PJ = Employment.PROJECT
FT = Employment.FULL_TIME


def make_lead(**overrides: Any) -> Lead:
    fields: dict[str, Any] = {"id": "f" * 64, "source": "board-a", "title": "DevOps Engineer"}
    fields.update(overrides)
    return Lead(**fields)


def points(criterion: str, cfg: ScoringConfig = CFG, **overrides: Any) -> tuple[float, str]:
    score = Scorer(cfg, now=NOW).score(make_lead(**overrides))
    part = score.breakdown[criterion]
    return part.points, part.note


# --- rate ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("eur", "expected", "note"),
    [
        (None, 15.0, "rate unknown"),
        (0.0, 0.0, "≈ 0 €/h"),
        (20.0, 0.0, "≈ 20 €/h"),
        (35.0, 0.0, "≈ 35 €/h"),
        (43.75, 10.0, "≈ 44 €/h"),
        (52.5, 20.0, "≈ 52 €/h"),
        (61.25, 30.0, "≈ 61 €/h"),
        (69.99, 40.0, "≈ 70 €/h"),  # 39.98 rounded to one decimal
        (70.0, 40.0, "≈ 70 €/h"),
        (150.0, 40.0, "≈ 150 €/h"),
    ],
)
def test_rate(eur: float | None, expected: float, note: str) -> None:
    assert points("rate", eur_per_hour=eur, eur_per_hour_max=eur) == (expected, note)


def test_rate_uses_the_midpoint() -> None:
    assert points("rate", eur_per_hour=52.5, eur_per_hour_max=70.0)[0] == 20.0


@pytest.mark.parametrize(
    ("fixed_eur", "expected", "note"),
    [
        (None, 15.0, "fixed price, amount unknown"),
        (100.0, 0.0, "fixed ≈ 100 €"),
        (300.0, 0.0, "fixed ≈ 300 €"),
        (1650.0, 20.0, "fixed ≈ 1650 €"),
        (3000.0, 40.0, "fixed ≈ 3000 €"),
        (10_000.0, 40.0, "fixed ≈ 10000 €"),
    ],
)
def test_rate_fixed_branch(fixed_eur: float | None, expected: float, note: str) -> None:
    result = points("rate", rate_period=RatePeriod.FIXED, fixed_eur=fixed_eur)
    assert result == (expected, note)


# --- stack ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stack", "expected", "note"),
    [
        ([], 0.0, "no stack match"),
        (["Jenkins"], 0.0, "no stack match"),  # not in config
        (["Kubernetes"], 10.0, "Kubernetes"),
        (["Helm"], 4.0, "Helm"),
        (["AWS"], 1.0, "cloud only: AWS"),
        (["AWS", "GCP"], 2.0, "cloud only: AWS, GCP"),
        (["Kubernetes", "K3S"], 20.0, "Kubernetes, K3S"),
        (["Helm", "AWS"], 5.0, "Helm, AWS"),
        (
            ["Kubernetes", "K3S", "Helm", "Ansible", "AWS"],
            29.0,
            "Kubernetes, K3S, Helm, Ansible, AWS",
        ),
        (["Kubernetes", "K3S", "Rancher"], 30.0, "Kubernetes, K3S, Rancher"),
        (["Kubernetes", "K3S", "Rancher", "HAProxy"], 30.0, "Kubernetes, K3S, Rancher, HAProxy"),
        (["Kubernetes", "K3S", "Helm", "Ansible", "Terraform"], 30.0, None),  # 32 capped
    ],
)
def test_stack(stack: list[str], expected: float, note: str | None) -> None:
    got, got_note = points("stack", stack=stack)
    assert got == expected
    if note is not None:
        assert got_note == note


def test_stack_note_orders_by_tier_and_shows_five() -> None:
    stack = ["AWS", "Helm", "Kubernetes", "Azure", "Ansible", "K3S", "GCP"]
    assert points("stack", stack=stack)[1] == "Kubernetes, K3S, Helm, Ansible, AWS"


# --- format ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("employment", "hours", "period", "expected", "note"),
    [
        ([PT], None, None, 15.0, "part-time"),
        ([PT], 10.0, None, 15.0, "part-time, 10 h/wk"),
        ([PT], 20.0, None, 15.0, "part-time, 20 h/wk"),  # boundary: ≤ 20 h
        ([PT], 21.0, None, 8.0, "part-time, 21 h/wk"),
        ([PT], 40.0, None, 8.0, "part-time, 40 h/wk"),
        ([CT], 15.0, None, 15.0, "contract, 15 h/wk"),
        ([RT], None, None, 15.0, "retainer"),
        ([PT, CT], None, None, 15.0, "contract/part-time"),
        ([PT, CT, RT], 25.0, None, 8.0, "contract/part-time/retainer, 25 h/wk"),
        ([CT, FT], None, None, 15.0, "contract"),  # flexible wins over full-time
        ([PJ], None, None, 10.0, "project / fixed"),
        ([], None, RatePeriod.FIXED, 10.0, "project / fixed"),
        ([PJ, FT], None, None, 10.0, "project / fixed"),
        ([FT], None, None, 3.0, "full-time"),
        ([FT], 40.0, None, 3.0, "full-time"),
        ([], None, None, 5.0, "format unknown"),
        ([], 10.0, None, 5.0, "format unknown"),
    ],
)
def test_format(
    employment: list[Employment],
    hours: float | None,
    period: RatePeriod | None,
    expected: float,
    note: str,
) -> None:
    result = points("format", employment=employment, hours_per_week=hours, rate_period=period)
    assert result == (expected, note)


# --- freshness ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("age", "expected", "note"),
    [
        (None, 0.0, "date unknown"),
        (timedelta(hours=-2), 10.0, "0 h old"),  # clock skew: from the future
        (timedelta(0), 10.0, "0 h old"),
        (timedelta(hours=1), 10.0, "1 h old"),
        (timedelta(hours=23, minutes=59), 10.0, "24 h old"),
        (timedelta(hours=24), 5.0, "24 h old"),
        (timedelta(hours=47, minutes=59), 5.0, "48 h old"),
        (timedelta(hours=48), 0.0, "2 d old"),
        (timedelta(days=5), 0.0, "5 d old"),
    ],
)
def test_freshness(age: timedelta | None, expected: float, note: str) -> None:
    posted_at = NOW - age if age is not None else None
    assert points("freshness", posted_at=posted_at) == (expected, note)


# --- client ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("company", "verified", "text_len", "expected", "note"),
    [
        (None, False, 0, 0.0, "anonymous, thin"),
        ("Acme Cloud GmbH", False, 0, 2.0, "named"),
        ("Confidential", False, 0, 0.0, "anonymous, thin"),
        ("Stealth Startup", False, 0, 0.0, "anonymous, thin"),
        ("Anonymous client", True, 0, 2.0, "verified"),
        (None, True, 0, 2.0, "verified"),
        (None, False, 599, 0.0, "anonymous, thin"),
        (None, False, 600, 1.0, "detailed"),
        ("Acme Cloud GmbH", True, 0, 4.0, "named, verified"),
        ("Acme Cloud GmbH", True, 600, 5.0, "named, verified, detailed"),
    ],
)
def test_client(
    company: str | None, verified: bool, text_len: int, expected: float, note: str
) -> None:
    result = points("client", company=company, verified=verified, raw_text="x" * text_len)
    assert result == (expected, note)


# --- total ----------------------------------------------------------------------


def _lead_examples() -> list[Lead]:
    return [
        make_lead(),
        make_lead(
            eur_per_hour=52.5,
            stack=["Kubernetes", "Helm"],
            employment=[PT],
            hours_per_week=15.0,
            posted_at=NOW - timedelta(hours=3),
            company="Acme Cloud GmbH",
        ),
        make_lead(
            eur_per_hour=80.0,
            stack=["Kubernetes", "K3S", "Rancher"],
            employment=[CT],
            posted_at=NOW,
            company="Acme Cloud GmbH",
            verified=True,
            raw_text="x" * 800,
        ),
        make_lead(rate_period=RatePeriod.FIXED, fixed_eur=1650.0, stack=["AWS"]),
    ]


@pytest.mark.parametrize(("index", "total"), [(0, 20.0), (1, 61.0), (2, 100.0), (3, 31.0)])
def test_total(index: int, total: float) -> None:
    score = Scorer(CFG, now=NOW).score(_lead_examples()[index])
    assert score.total == total


@pytest.mark.parametrize("lead", _lead_examples())
def test_total_is_the_sum_of_the_breakdown(lead: Lead) -> None:
    score = Scorer(CFG, now=NOW).score(lead)
    assert score.lead_id == lead.id
    assert list(score.breakdown) == ["rate", "stack", "format", "freshness", "client"]
    assert score.total == pytest.approx(sum(c.points for c in score.breakdown.values()))
    assert 0 <= score.total <= 100
    for name, part in score.breakdown.items():
        assert part.max_points == getattr(CFG.weights, name)
        assert 0 <= part.points <= part.max_points


def test_points_never_exceed_a_lowered_weight() -> None:
    cfg = CFG.model_copy(
        update={"weights": Weights(rate=10, stack=5, format=5, freshness=5, client=2)}
    )
    lead = _lead_examples()[2]
    score = Scorer(cfg, now=NOW).score(lead)
    assert {k: v.points for k, v in score.breakdown.items()} == {
        "rate": 10.0,
        "stack": 5.0,
        "format": 5.0,
        "freshness": 5.0,
        "client": 2.0,
    }
    assert score.total == 27.0
    unknown = Scorer(cfg, now=NOW).score(make_lead())
    assert unknown.breakdown["rate"].points == 10.0  # 15 unknown points, capped at the weight
