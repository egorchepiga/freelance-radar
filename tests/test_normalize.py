"""RawLead -> Lead: rates, currencies, periods, hours, employment, remote, location, stack."""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from radar.config import Config, ScoringConfig, StackScoring
from radar.fx import Rates
from radar.models import Employment, Lead, RatePeriod, RawLead
from radar.normalize import (
    classify_employment,
    detect_employment,
    detect_remote,
    detect_restrictions,
    detect_stack,
    find_money,
    hourly,
    normalize,
)

RATES = Rates(day=date(2026, 12, 4), per_eur={"USD": 1.08, "GBP": 0.83})
STACK = StackScoring(
    strong=["Kubernetes|K8s", "K3S", "Rancher"],
    medium=["Helm", "Ansible", "Terraform"],
    weak=["AWS", "GCP"],
)
CFG = Config(scoring=ScoringConfig(stack=STACK))

PT = Employment.PART_TIME
CT = Employment.CONTRACT
RT = Employment.RETAINER
PJ = Employment.PROJECT
FT = Employment.FULL_TIME


def make(text: str = "", **fields: Any) -> Lead:
    fields.setdefault("source", "board-a")
    fields.setdefault("title", "DevOps Engineer")
    return normalize(RawLead(text=text, **fields), RATES, CFG)


# --- rates ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "period", "currency", "eur_mid", "eur_max"),
    [
        # exactly at the 35 €/h floor, via every period rule
        ("Rate: 35 €/h", RatePeriod.HOUR, "EUR", 35.0, 35.0),
        ("Rate: €35/hour", RatePeriod.HOUR, "EUR", 35.0, 35.0),
        ("EUR 35 per hour", RatePeriod.HOUR, "EUR", 35.0, 35.0),
        ("€280 per day", RatePeriod.DAY, "EUR", 35.0, 35.0),
        ("€5,600 per month", RatePeriod.MONTH, "EUR", 35.0, 35.0),  # / 160
        ("€72,800 per year", RatePeriod.YEAR, "EUR", 35.0, 35.0),  # / 2080
        # monthly with hours: / (h × 4.33)
        ("€6,400 per month, 20 hours per week", RatePeriod.MONTH, "EUR", 73.9, 73.9),
        ("€3,031 per month, 20 hours per week", RatePeriod.MONTH, "EUR", 35.0, 35.0),
        ("€6,400 per month", RatePeriod.MONTH, "EUR", 40.0, 40.0),
        # day / 8
        ("€480/day", RatePeriod.DAY, "EUR", 60.0, 60.0),
        # year with hours: / (h × 52)
        ("€52,000 per year, 25 hours per week", RatePeriod.YEAR, "EUR", 40.0, 40.0),
        # ranges and conversion (USD 1.08, GBP 0.83 per EUR)
        ("$65-80/hour", RatePeriod.HOUR, "USD", 67.13, 74.07),
        ("EUR 60-75/hour", RatePeriod.HOUR, "EUR", 67.5, 75.0),
        ("Rate €45 – €60 / h", RatePeriod.HOUR, "EUR", 52.5, 60.0),
        ("$164k - $205k", RatePeriod.YEAR, "USD", 82.13, 91.26),  # period guessed
        ("£50/h", RatePeriod.HOUR, "GBP", 60.24, 60.24),
        ("100 USDT/hour", RatePeriod.HOUR, "USDT", 92.59, 92.59),
        ("€62,50/h", RatePeriod.HOUR, "EUR", 62.5, 62.5),
        ("Hourly rate: €250", RatePeriod.HOUR, "EUR", 250.0, 250.0),  # not a day rate
        ("We raised $170 million in funding; we pay €60/h", RatePeriod.HOUR, "EUR", 60.0, 60.0),
    ],
)
def test_rate_to_eur_per_hour(
    text: str, period: RatePeriod, currency: str, eur_mid: float, eur_max: float
) -> None:
    lead = make(text)
    assert lead.rate_period is period
    assert lead.currency == currency
    assert lead.eur_per_hour == pytest.approx(eur_mid, abs=0.01)
    assert lead.eur_per_hour_max == pytest.approx(eur_max, abs=0.01)
    assert lead.fixed_eur is None


@pytest.mark.parametrize(
    ("text", "low", "high", "currency"),
    [
        ("$65-80/hour", 65.0, 80.0, "USD"),
        ("EUR 60-75/hour", 60.0, 75.0, "EUR"),
        ("$164k - $205k", 164_000.0, 205_000.0, "USD"),
        ("$120-150k", 120_000.0, 150_000.0, "USD"),
        ("€8k/month", 8_000.0, 8_000.0, "EUR"),
    ],
)
def test_rate_range_bounds(text: str, low: float, high: float, currency: str) -> None:
    lead = make(text)
    assert (lead.rate_min, lead.rate_max, lead.currency) == (low, high, currency)


@pytest.mark.parametrize(
    ("text", "low", "high", "period"),
    [
        ("от 200 000 до 280 000 ₽", 200_000.0, 280_000.0, RatePeriod.MONTH),
        ("200.000-280.000 Рублей на руки", 200_000.0, 280_000.0, RatePeriod.MONTH),
        ("Зарплата от 250 тыс. руб.", 250_000.0, 250_000.0, RatePeriod.MONTH),
        ("1 200 000 руб. в год", 1_200_000.0, 1_200_000.0, RatePeriod.YEAR),
        ("3 500 руб/час", 3_500.0, 3_500.0, RatePeriod.HOUR),
    ],
)
def test_rouble_rate_is_kept_but_not_converted(
    text: str, low: float, high: float, period: RatePeriod
) -> None:
    lead = make(text)
    assert lead.currency == "RUB"
    assert (lead.rate_min, lead.rate_max, lead.rate_period) == (low, high, period)
    assert lead.eur_per_hour is None
    assert lead.eur_per_hour_max is None


@pytest.mark.parametrize(
    ("text", "fixed_eur"),
    [
        ("Fixed price: €1,500 for a cluster migration", 1500.0),
        ("Budget: $2,160", 2000.0),
        ("Бюджет: 900 EUR", 900.0),
    ],
)
def test_fixed_price(text: str, fixed_eur: float) -> None:
    lead = make(text)
    assert lead.rate_period is RatePeriod.FIXED
    assert lead.fixed_eur == pytest.approx(fixed_eur)
    assert lead.eur_per_hour is None
    assert lead.eur_per_hour_max is None
    assert PJ in lead.employment


def test_fixed_price_project_keeps_employment_order() -> None:
    lead = make("Budget: €2,000. Part-time is fine.", employment_hint="Full-Time")
    assert lead.employment == [PT, PJ, FT]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Competitive pay, send us a message for details",
        "We raised $170 million in funding",
        "Backed by a $5M seed round",
        "Team of 15, 3 offices",
        "2.5 млн руб инвестиций",
    ],
)
def test_unknown_rate(text: str) -> None:
    lead = make(text)
    assert lead.rate_min is None
    assert lead.rate_max is None
    assert lead.currency is None
    assert lead.rate_period is None
    assert lead.eur_per_hour is None
    assert lead.eur_per_hour_max is None
    assert lead.fixed_eur is None


def test_big_numbers_are_not_money() -> None:
    assert find_money("Series B: $170 million in funding") == []
    assert find_money("$5M seed round") == []


@pytest.mark.parametrize(
    ("period", "amount", "hours", "expected"),
    [
        (RatePeriod.HOUR, 50.0, None, 50.0),
        (RatePeriod.HOUR, 50.0, 10.0, 50.0),
        (RatePeriod.DAY, 400.0, None, 50.0),
        (RatePeriod.MONTH, 8_000.0, None, 50.0),
        (RatePeriod.MONTH, 4_330.0, 20.0, 50.0),
        (RatePeriod.YEAR, 104_000.0, None, 50.0),
        (RatePeriod.YEAR, 52_000.0, 20.0, 50.0),
        (RatePeriod.FIXED, 5_000.0, None, None),
    ],
)
def test_hourly_rules(
    period: RatePeriod, amount: float, hours: float | None, expected: float | None
) -> None:
    result = hourly(amount, period, hours)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


# --- structured fields win ---------------------------------------------------


def test_structured_salary_wins_over_text() -> None:
    lead = make(
        "Pay: €20/h",
        salary_min=60.0,
        salary_max=80.0,
        salary_currency="usd",
        salary_period=RatePeriod.HOUR,
    )
    assert (lead.rate_min, lead.rate_max, lead.currency) == (60.0, 80.0, "USD")
    assert lead.rate_period is RatePeriod.HOUR
    assert lead.eur_per_hour == pytest.approx(64.81, abs=0.01)
    assert lead.eur_per_hour_max == pytest.approx(74.07, abs=0.01)


@pytest.mark.parametrize(
    ("fields", "period", "eur_max"),
    [
        ({"salary_min": 120_000.0, "salary_max": 156_000.0}, RatePeriod.YEAR, 75.0),
        ({"salary_max": 90.0, "salary_period": RatePeriod.HOUR}, RatePeriod.HOUR, 90.0),
        ({"salary_min": 90.0, "salary_period": RatePeriod.HOUR}, RatePeriod.HOUR, 90.0),
    ],
)
def test_structured_salary_partial(
    fields: dict[str, Any], period: RatePeriod, eur_max: float
) -> None:
    lead = make("", salary_currency="EUR", **fields)
    assert lead.rate_period is period
    assert lead.eur_per_hour_max == pytest.approx(eur_max)


def test_structured_salary_without_currency_is_ignored() -> None:
    lead = make("€40/h", salary_min=90.0, salary_max=100.0)
    assert lead.currency == "EUR"
    assert lead.eur_per_hour == 40.0


# --- hours per week ------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "hours"),
    [
        ("15-20 hours per week", 20.0),
        ("15 ч/нед", 15.0),
        ("20h/week", 20.0),
        ("10 hours a week", 10.0),
        ("10 часов в неделю", 10.0),
        ("Flexible schedule", None),
    ],
)
def test_hours_per_week(text: str, hours: float | None) -> None:
    assert make(text).hours_per_week == hours


def test_hours_from_tags() -> None:
    assert make("", tags=("devops", "20 hours per week")).hours_per_week == 20.0


# --- employment ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Part-time SRE", [PT]),
        ("Fractional platform lead", [PT]),
        ("Freelance, B2B", [CT]),
        ("Contractor, 6 months", [CT]),
        ("DevOps Engineer (Contract)", [CT]),
        ("Monthly retainer", [RT]),
        ("Project-based work", [PJ]),
        ("One-off audit", [PJ]),
        ("Full-time, permanent role", [FT]),
        ("Full-time or contract", [CT, FT]),
        ("Smart Contract Engineer", []),
        ("Senior smart-contract engineer", []),
        ("smart-contract security, full-time", [FT]),
        ("Overlap with counterpart time zones", []),
        ("Неполный рабочий день. Можно удалённо.", [PT]),
        ("Полный рабочий день", [FT]),
        ("Частичная занятость", [PT]),
        ("Занятость: полная", [FT]),
        ("Высшее образование обязательно", []),
        ("Разовая задача", [PJ]),
        ("Разработка смарт-контрактов", []),
        ("фриланс", [CT]),
        ("", []),
    ],
)
def test_detect_employment(text: str, expected: list[Employment]) -> None:
    assert detect_employment(text) == expected


@pytest.mark.parametrize(
    ("hint", "title", "text", "expected"),
    [
        # a structured hint is the base; free text adds only explicit part-time
        (
            "Full-Time",
            "DevOps Engineer",
            "Benefits. We sign an employment contract. Contract work for vendors.",
            [FT],
        ),
        ("Full-Time", "DevOps Engineer", "Full-time, but part-time considered", [PT, FT]),
        ("Full-Time", "DevOps Engineer (Contract)", "Freelance, retainer, one-off", [FT]),
        ("FULL_TIME", "SRE", "", [FT]),
        ("CONTRACTOR", "SRE", "", [CT]),
        ("Contract", "SRE", "Full-time hours expected", [CT]),
        ("Part-time", "SRE", "", [PT]),
        # an unknown hint is ignored
        ("Internship", "SRE", "Freelance is fine", [CT]),
        # no hint: title and tags are read loosely
        (None, "Site Reliability Engineer (Contract)", "", [CT]),
        (None, "Smart Contract Engineer", "", []),
        # no hint: the description needs employment context for CONTRACT
        (None, "Platform Engineer", "You will run smart contract audits.", []),
        (None, "Platform Engineer", "Every hire signs an employment contract.", []),
        (None, "Platform Engineer", "We are a B2B SaaS company.", []),
        (None, "Platform Engineer", "This is a contract role.", [CT]),
        (None, "Platform Engineer", "On a contract basis.", [CT]),
        (None, "Platform Engineer", "6-month contract, extension possible.", [CT]),
        (None, "Platform Engineer", "Contract (6 months).", [CT]),
        (None, "Platform Engineer", "Contract-to-hire.", [CT]),
        (None, "Platform Engineer", "Freelance engagement.", [CT]),
        (None, "Platform Engineer", "Оплата по договору B2B.", [CT]),
        (None, "Platform Engineer", "Работа по контракту.", [CT]),
        (None, "Platform Engineer", "Full-time. Contractors welcome.", [CT, FT]),
        (None, "Platform Engineer", "Неполный рабочий день.", [PT]),
    ],
)
def test_classify_employment(
    hint: str | None, title: str, text: str, expected: list[Employment]
) -> None:
    assert classify_employment(hint, title, text) == expected


def test_employment_hint_and_tags_through_normalize() -> None:
    lead = make("Long text about our employment contract.", employment_hint="Full-Time")
    assert lead.employment == [FT]
    assert make("", tags=("contract", "devops")).employment == [CT]


# --- remote and location -------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "hint", "expected"),
    [
        ("Fully remote", None, True),
        ("Remote-first team", None, True),
        ("Office only, no remote", None, False),
        ("Office only, no remote", True, False),  # explicit text beats the hint
        ("We are not remote", None, False),
        ("Hybrid, 3 days a week in the office", None, False),
        ("Hybrid or remote", None, True),
        ("On-site in a client datacenter", None, False),
        ("Работа удалённо", None, True),
        ("Можно удаленно", None, True),
        ("Без удалёнки, только офис", None, False),
        ("Гибридный формат", None, False),
        ("", None, None),
        ("", True, True),
        ("", False, False),
    ],
)
def test_detect_remote(text: str, hint: bool | None, expected: bool | None) -> None:
    assert detect_remote(text, hint) is expected


def test_remote_from_location_and_hint() -> None:
    assert make("", location="Remote").remote is True
    assert make("", remote_hint=True).remote is True
    assert make("Great team").remote is None


@pytest.mark.parametrize(
    ("location", "text", "expected"),
    [
        ("US Only", "", ["US Only"]),
        ("Anywhere in the World", "", []),
        ("Worldwide", "", []),
        ("Remote", "", []),
        ("Remote - Worldwide", "", []),
        ("USA", "We hire worldwide", []),  # location ignored when the text says worldwide
        ("Germany", "", ["Germany"]),
        (None, "EU only, CET overlap", ["EU only"]),
        (None, "Candidates: U.S. only", ["U.S. only"]),
        (None, "US-only role", ["US only"]),
        (None, "Contact us only via the form", []),
        ("US Only", "US only", ["US Only"]),  # no duplicate label
        (None, "", []),
    ],
)
def test_detect_restrictions(location: str | None, text: str, expected: list[str]) -> None:
    assert detect_restrictions(location, text) == expected


def test_restrictions_through_normalize() -> None:
    assert make("", location="US Only").location_restrictions == ["US Only"]
    assert make("Hiring worldwide", location="Canada").location_restrictions == []


# --- stack ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("We run K8s with Helm on AWS", ["Kubernetes", "Helm", "AWS"]),
        ("kubernetes and k8s", ["Kubernetes"]),
        ("K3s at the edge, managed by rancher", ["K3S", "Rancher"]),
        ("Terraform, GCP", ["Terraform", "GCP"]),
        ("Kubernetesque", []),
        ("Python, Django", []),
    ],
)
def test_detect_stack(text: str, expected: list[str]) -> None:
    keywords = [*STACK.strong, *STACK.medium, *STACK.weak]
    assert detect_stack(text, keywords) == expected


def test_stack_from_title_text_and_tags() -> None:
    lead = make("Day to day: Ansible.", title="K8s Platform Engineer", tags=("terraform",))
    assert lead.stack == ["Kubernetes", "Ansible", "Terraform"]


# --- identity and passthrough ------------------------------------------------


def test_lead_identity_and_passthrough() -> None:
    first = make("x", url="https://jobs.example.com/42?utm_source=feed", company="Acme Cloud")
    second = make("y", url="https://JOBS.example.com/42/", company="Acme Cloud", source="b")
    assert first.id == second.id
    assert first.company == "Acme Cloud"
    assert first.raw_text == "x"
    assert make("", verified=True).verified is True
