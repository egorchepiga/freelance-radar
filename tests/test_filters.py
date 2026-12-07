"""Drop rules (in order), sanctions markers with negation, duplicates and flags."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from radar.config import FilterConfig
from radar.filters import FilterState, LeadFilter, dedupe_key
from radar.models import DropReason, Employment, Flag, Lead, RatePeriod, lead_id

CFG = FilterConfig(
    floor_eur_per_hour=35.0,
    topic_title_keywords=["DevOps", "SRE", "Platform", "Kubernetes"],
    topic_text_min_strong_hits=2,
    ai_training_keywords=["AI training"],
    rub_markers=["₽", "RUB", "руб", "рублей", "на руки"],
    ru_domains=[".ru", ".su", ".рф"],
    ru_entity_markers=["ООО", "РФ", "РБ", "Russia", "Russia-based"],
    telco_markers=["telecom", "mobile operator", "Examplecom"],
    oncall_markers=["24/7", "on-call"],
    crypto_markers=["crypto", "web3", "DeFi"],
    crypto_unclear_markers=["DAO", "stealth", "anonymous"],
    part_time_hint_markers=["part-time considered", "contractors welcome"],
    allowed_regions=["Worldwide", "Europe", "EU", "EMEA"],
)
STRONG = ["Kubernetes|K8s", "K3S", "Rancher"]


def make_lead(**overrides: Any) -> Lead:
    fields: dict[str, Any] = {
        "source": "board-a",
        "title": "Senior DevOps Engineer",
        "company": "Acme Cloud GmbH",
        "url": "https://jobs.example.com/1",
        "remote": True,
        "employment": [Employment.CONTRACT],
        "currency": "EUR",
        "rate_period": RatePeriod.HOUR,
        "eur_per_hour": 60.0,
        "eur_per_hour_max": 60.0,
        "stack": ["Kubernetes"],
        "raw_text": "Kubernetes platform work, 20 hours per week.",
    }
    fields.update(overrides)
    fields.setdefault(
        "id",
        lead_id(
            fields["url"], company=fields["company"], title=fields["title"], source=fields["source"]
        ),
    )
    return Lead(**fields)


def apply(lead: Lead, cfg: FilterConfig = CFG, state: FilterState | None = None) -> Lead:
    return LeadFilter(cfg, strong_stack=STRONG, state=state).apply(lead)


def test_clean_lead_passes_without_flags() -> None:
    result = apply(make_lead())
    assert result.drop_reason is None
    assert result.drop_detail is None
    assert result.flags == []
    assert result.flag_details == {}


# --- every drop code with its detail ----------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "reason", "detail"),
    [
        (
            {"currency": "RUB", "eur_per_hour": None, "eur_per_hour_max": None},
            DropReason.RUB_PAYMENT,
            "rate quoted in RUB",
        ),
        (
            {"currency": None, "raw_text": "Оплата 250 000 руб. в месяц"},
            DropReason.RUB_PAYMENT,
            "marker 'руб'",
        ),
        ({"raw_text": "200 тыс. на руки"}, DropReason.RUB_PAYMENT, "marker 'на руки'"),
        ({"raw_text": "Salary in RUB"}, DropReason.RUB_PAYMENT, "marker 'RUB'"),
        (
            {"url": "https://hh.example-company.ru/vacancy/1"},
            DropReason.RU_ENTITY,
            "domain hh.example-company.ru",
        ),
        (
            {"url": "https://example-company.ru:8443/jobs/1"},
            DropReason.RU_ENTITY,
            "domain example-company.ru",
        ),
        (
            {"url": "https://jobs.example-company.su/1"},
            DropReason.RU_ENTITY,
            "domain jobs.example-company.su",
        ),
        (
            {"raw_text": "Company site: example-company.ru, apply there."},
            DropReason.RU_ENTITY,
            "domain example-company.ru",
        ),
        (
            {"raw_text": "Send your CV to jobs@example-company.ru"},
            DropReason.RU_ENTITY,
            "domain example-company.ru",
        ),
        ({"raw_text": "Подробнее на пример.рф"}, DropReason.RU_ENTITY, "domain пример.рф"),
        ({"company": "ООО Ромашка"}, DropReason.RU_ENTITY, "marker 'ООО'"),
        ({"raw_text": "Russia-based product team"}, DropReason.RU_ENTITY, "marker 'Russia'"),
        ({"raw_text": "Офис в РФ"}, DropReason.RU_ENTITY, "marker 'РФ'"),
        ({"remote": False}, DropReason.NOT_REMOTE, "on-site or hybrid"),
        (
            {"location_restrictions": ["US only"]},
            DropReason.NOT_REMOTE,
            "remote only from US only",
        ),
        (
            {"location_restrictions": ["US only", "Canada"]},
            DropReason.NOT_REMOTE,
            "remote only from US only, Canada",
        ),
        (
            {"employment": [Employment.FULL_TIME]},
            DropReason.FULL_TIME_ONLY,
            "full-time, no part-time or contract option",
        ),
        (
            {"title": "Senior Frontend Developer", "stack": []},
            DropReason.OFF_TOPIC,
            "title 'Senior Frontend Developer' is not DevOps/SRE/platform/infra",
        ),
        (
            {"eur_per_hour": 30.0, "eur_per_hour_max": 34.99},
            DropReason.BELOW_FLOOR,
            "≈ 34.99 €/h at best, floor 35 €/h",
        ),
        (
            {"eur_per_hour": 20.0, "eur_per_hour_max": 20.0},
            DropReason.BELOW_FLOOR,
            "≈ 20 €/h at best, floor 35 €/h",
        ),
    ],
)
def test_drop_reason_and_detail(overrides: dict[str, Any], reason: DropReason, detail: str) -> None:
    result = apply(make_lead(**overrides))
    assert result.drop_reason is reason
    assert result.drop_detail == detail
    assert result.dropped


def test_duplicate_detail() -> None:
    lead_filter = LeadFilter(CFG, strong_stack=STRONG)
    assert lead_filter.apply(make_lead()).drop_reason is None
    second = lead_filter.apply(make_lead(source="board-b"))
    assert second.drop_reason is DropReason.DUPLICATE
    assert second.drop_detail == "same URL as in board-a"


# --- rule order ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        # a rouble-paid on-site job is a sanctions drop, not "not remote"
        ({"currency": "RUB", "eur_per_hour_max": None, "remote": False}, DropReason.RUB_PAYMENT),
        ({"raw_text": "Оплата в руб.", "remote": False}, DropReason.RUB_PAYMENT),
        (
            {"raw_text": "300 000 ₽, офис на example-company.ru", "remote": False},
            DropReason.RUB_PAYMENT,
        ),
        ({"url": "https://example-company.ru/1", "remote": False}, DropReason.RU_ENTITY),
        (
            {
                "company": "ООО Ромашка",
                "employment": [Employment.FULL_TIME],
                "eur_per_hour_max": 10.0,
            },
            DropReason.RU_ENTITY,
        ),
        (
            {
                "remote": False,
                "employment": [Employment.FULL_TIME],
                "title": "Frontend Developer",
                "eur_per_hour_max": 10.0,
            },
            DropReason.NOT_REMOTE,
        ),
        (
            {
                "employment": [Employment.FULL_TIME],
                "title": "Frontend Developer",
                "eur_per_hour_max": 10.0,
            },
            DropReason.FULL_TIME_ONLY,
        ),
        ({"title": "Frontend Developer", "eur_per_hour_max": 10.0}, DropReason.OFF_TOPIC),
    ],
)
def test_first_matching_rule_wins(overrides: dict[str, Any], reason: DropReason) -> None:
    assert apply(make_lead(**overrides)).drop_reason is reason


def test_duplicate_runs_before_sanctions() -> None:
    state = FilterState()
    rub = {"currency": "RUB", "eur_per_hour_max": None}
    assert apply(make_lead(**rub), state=state).drop_reason is DropReason.RUB_PAYMENT
    again = apply(make_lead(source="board-b", **rub), state=state)
    assert again.drop_reason is DropReason.DUPLICATE


def test_sanctions_drop_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="radar.filters"):
        apply(make_lead(raw_text="Оплата в руб."))
    assert "sanctions drop rub_payment" in caplog.text


# --- negated sanctions markers ------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Работаем с клиентами из любых стран, кроме РФ/РБ.",
        "Кандидаты из любых стран кроме РБ/РФ",
        "Contractors from anywhere except Russia",
        "Open worldwide, except Belarus and Russia",
        "Excluding: Russia",
        "Все страны, за исключением РФ",
        "Ищем специалиста не из РФ",
        "No Russia-based companies, please",
        "We pay in EUR or USD, no RUB",
    ],
)
def test_negated_marker_does_not_drop(text: str) -> None:
    result = apply(make_lead(raw_text=text))
    assert result.drop_reason is None, result.drop_detail


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("Кроме того, ООО Ромашка оплачивает обучение", DropReason.RU_ENTITY),
        ("The client is Russia-based", DropReason.RU_ENTITY),
        ("Remote across the EU; payroll in Russia", DropReason.RU_ENTITY),
        ("We have no office, Russia-based team", DropReason.RU_ENTITY),
        ("Casino Russia", DropReason.RU_ENTITY),
        ("Кроме РФ работаем и с РБ", DropReason.RU_ENTITY),
        ("Payment in RUB, except for bonuses", DropReason.RUB_PAYMENT),
    ],
)
def test_unnegated_marker_drops(text: str, reason: DropReason) -> None:
    assert apply(make_lead(raw_text=text)).drop_reason is reason


def test_negated_marker_does_not_hide_a_ru_domain() -> None:
    lead = make_lead(raw_text="Anywhere except Russia. Apply at example-company.ru")
    result = apply(lead)
    assert result.drop_reason is DropReason.RU_ENTITY
    assert result.drop_detail == "domain example-company.ru"


@pytest.mark.parametrize(
    "text",
    [
        "Tooling: Node.js, ASP.NET, Next.js",
        "Docs at docs.example.com, mail jobs@example.com",
        "Ruby and Rust experience",
        "We run example.run and example.russ",
    ],
)
def test_non_ru_domains_pass(text: str) -> None:
    assert apply(make_lead(raw_text=text)).drop_reason is None


# --- below floor ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("eur_max", "dropped"),
    [
        (None, False),  # unknown rate is kept
        (100.0, False),
        (35.01, False),
        (35.0, False),  # exactly the floor passes
        (34.99, True),
        (0.0, True),
    ],
)
def test_floor_boundary(eur_max: float | None, dropped: bool) -> None:
    result = apply(make_lead(eur_per_hour=eur_max, eur_per_hour_max=eur_max))
    assert (result.drop_reason is DropReason.BELOW_FLOOR) is dropped


def test_floor_uses_the_best_case_of_a_range() -> None:
    lead = make_lead(eur_per_hour=30.0, eur_per_hour_max=40.0)
    assert apply(lead).drop_reason is None


def test_floor_is_configurable() -> None:
    cfg = CFG.model_copy(update={"floor_eur_per_hour": 50.0})
    result = apply(make_lead(eur_per_hour_max=49.5), cfg=cfg)
    assert result.drop_reason is DropReason.BELOW_FLOOR
    assert result.drop_detail == "≈ 49.5 €/h at best, floor 50 €/h"


@pytest.mark.parametrize("fixed_eur", [None, 10.0, 34.0, 300.0, 5000.0])
def test_fixed_price_never_hits_the_floor(fixed_eur: float | None) -> None:
    lead = make_lead(
        rate_period=RatePeriod.FIXED,
        fixed_eur=fixed_eur,
        eur_per_hour=None,
        eur_per_hour_max=None,
        employment=[Employment.PROJECT],
    )
    assert apply(lead).drop_reason is None


# --- duplicates -------------------------------------------------------------------------


def test_duplicate_same_url_within_run() -> None:
    lead_filter = LeadFilter(CFG, strong_stack=STRONG)
    first = make_lead(url="https://jobs.example.com/7?utm_source=feed")
    second = make_lead(
        url="https://JOBS.example.com/7/", source="board-b", title="Other title", company=None
    )
    second = second.model_copy(update={"id": first.id})  # normalize derives the id from the URL
    assert lead_filter.apply(first).drop_reason is None
    result = lead_filter.apply(second)
    assert result.drop_reason is DropReason.DUPLICATE
    assert result.drop_detail == "same URL as in board-a"


@pytest.mark.parametrize(
    ("company", "title"),
    [
        ("Acme Cloud GmbH", "Senior DevOps Engineer"),
        ("ACME cloud, GmbH", "senior devops engineer!"),
        ("  Acme   Cloud GmbH ", "Senior DevOps-Engineer"),
    ],
)
def test_duplicate_same_company_and_title_from_another_source(company: str, title: str) -> None:
    lead_filter = LeadFilter(CFG, strong_stack=STRONG)
    assert lead_filter.apply(make_lead()).drop_reason is None
    other = make_lead(
        source="board-b", url="https://other.example.org/9", company=company, title=title
    )
    result = lead_filter.apply(other)
    assert result.drop_reason is DropReason.DUPLICATE
    assert result.drop_detail == "same company and title as in board-a"


def test_same_title_without_company_is_not_a_duplicate() -> None:
    lead_filter = LeadFilter(CFG, strong_stack=STRONG)
    assert lead_filter.apply(make_lead(company=None)).drop_reason is None
    other = make_lead(company=None, url="https://other.example.org/9", source="board-b")
    assert lead_filter.apply(other).drop_reason is None


def test_different_title_same_company_is_not_a_duplicate() -> None:
    lead_filter = LeadFilter(CFG, strong_stack=STRONG)
    assert lead_filter.apply(make_lead()).drop_reason is None
    other = make_lead(title="Platform Engineer", url="https://jobs.example.com/2")
    assert lead_filter.apply(other).drop_reason is None


def test_dropped_leads_are_registered_too() -> None:
    state = FilterState()
    apply(make_lead(remote=False), state=state)
    lead = make_lead()
    assert state.run_ids == {lead.id: "board-a"}
    assert state.run_keys == {dedupe_key(lead): "board-a"}


@pytest.mark.parametrize("by", ["id", "key"])
def test_duplicate_across_runs(by: str) -> None:
    lead = make_lead()
    state = FilterState(
        seen_ids={lead.id} if by == "id" else set(),
        seen_keys={dedupe_key(lead)} if by == "key" else set(),
    )
    result = apply(lead, state=state)
    assert result.drop_reason is DropReason.DUPLICATE
    assert result.drop_detail == "already seen in an earlier run"


def test_seen_key_needs_a_company() -> None:
    lead = make_lead(company=None)
    state = FilterState(seen_keys={dedupe_key(lead)})
    assert apply(lead, state=state).drop_reason is None


def test_dedupe_key() -> None:
    lead = make_lead(company="Acme  Cloud, GmbH", title="DevOps / SRE (Contract)")
    assert dedupe_key(lead) == "acme cloud gmbh|devops sre contract"
    assert dedupe_key(make_lead(company=None, title="SRE")) == "|sre"


# --- remote and regions ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("restrictions", "dropped"),
    [
        ([], False),
        (["EU only"], False),
        (["Europe"], False),
        (["Remote - EMEA"], False),
        (["US only", "Europe"], False),  # one allowed region is enough
        (["US only"], True),
        (["Germany"], True),
    ],
)
def test_allowed_regions(restrictions: list[str], dropped: bool) -> None:
    result = apply(make_lead(location_restrictions=restrictions))
    assert (result.drop_reason is DropReason.NOT_REMOTE) is dropped


def test_empty_allowed_regions_disable_the_location_check() -> None:
    cfg = CFG.model_copy(update={"allowed_regions": []})
    assert apply(make_lead(location_restrictions=["US only"]), cfg=cfg).drop_reason is None


@pytest.mark.parametrize(("remote", "dropped"), [(True, False), (None, False), (False, True)])
def test_unknown_remote_is_kept(remote: bool | None, dropped: bool) -> None:
    result = apply(make_lead(remote=remote))
    assert (result.drop_reason is DropReason.NOT_REMOTE) is dropped


# --- full-time and topic ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("employment", "text", "dropped"),
    [
        ([Employment.FULL_TIME], "", True),
        ([Employment.FULL_TIME], "Part-time considered for the right person.", False),
        ([Employment.FULL_TIME], "Contractors welcome.", False),
        ([Employment.FULL_TIME, Employment.CONTRACT], "", False),
        ([Employment.PART_TIME, Employment.FULL_TIME], "", False),
        ([], "", False),  # unknown format is kept
        ([Employment.PROJECT], "", False),
    ],
)
def test_full_time_only(employment: list[Employment], text: str, dropped: bool) -> None:
    result = apply(make_lead(employment=employment, raw_text=text))
    assert (result.drop_reason is DropReason.FULL_TIME_ONLY) is dropped


@pytest.mark.parametrize(
    ("title", "stack", "text", "dropped"),
    [
        ("Senior DevOps Engineer", [], "", False),
        ("SRE", [], "", False),
        ("Kubernetes Administrator", [], "", False),
        ("AI Training Specialist", [], "AI training for code models", False),
        ("Backend Engineer", ["Kubernetes", "Rancher"], "", False),  # 2 strong hits
        ("Backend Engineer", ["Kubernetes", "K3S", "Rancher"], "", False),
        ("Backend Engineer", ["Kubernetes"], "", True),  # 1 strong hit
        ("Backend Engineer", ["Kubernetes", "Helm", "Terraform"], "", True),  # medium don't count
        ("Backend Engineer", [], "", True),
        ("Developer Relations", [], "We love DevOps culture", True),  # title only
    ],
)
def test_off_topic(title: str, stack: list[str], text: str, dropped: bool) -> None:
    result = apply(make_lead(title=title, stack=stack, raw_text=text))
    assert (result.drop_reason is DropReason.OFF_TOPIC) is dropped


# --- flags --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "flag", "detail"),
    [
        ({"company": "Examplecom Mobile"}, Flag.TELCO_CONFLICT, "Examplecom"),
        (
            {"raw_text": "Core network for a mobile operator, telecom grade"},
            Flag.TELCO_CONFLICT,
            "telecom, mobile operator",
        ),
        ({"raw_text": "Participate in a 24/7 on-call rotation"}, Flag.ONCALL_24_7, "24/7"),
        ({"raw_text": "Light on-call duty"}, Flag.ONCALL_24_7, "on-call"),
        (
            {"company": None, "raw_text": "Infra for a DeFi protocol"},
            Flag.CRYPTO_UNCLEAR_ENTITY,
            "crypto project without a named company",
        ),
        (
            {"company": "Stealth Labs", "raw_text": "Web3 infra team"},
            Flag.CRYPTO_UNCLEAR_ENTITY,
            "crypto project, 'stealth'",
        ),
        (
            {"raw_text": "Crypto exchange; the DAO votes on the budget"},
            Flag.CRYPTO_UNCLEAR_ENTITY,
            "crypto project, 'DAO'",
        ),
        (
            {"employment": [Employment.CONTRACT, Employment.FULL_TIME]},
            Flag.FULL_TIME_MAYBE_PT,
            "full-time, but part-time/contract is mentioned",
        ),
        (
            {"employment": [Employment.FULL_TIME], "raw_text": "Part-time considered."},
            Flag.FULL_TIME_MAYBE_PT,
            "full-time, but part-time/contract is mentioned",
        ),
    ],
)
def test_flags(overrides: dict[str, Any], flag: Flag, detail: str) -> None:
    result = apply(make_lead(**overrides))
    assert result.flags == [flag]
    assert result.flag_details == {flag.value: detail}
    assert result.drop_reason is None  # flags never drop


@pytest.mark.parametrize(
    "overrides",
    [
        {"raw_text": "Crypto payments team", "company": "Acme Chain AG"},  # named, nothing unclear
        {"employment": [Employment.FULL_TIME]},  # dropped instead, see test_full_time_only
        {"employment": [Employment.CONTRACT, Employment.PART_TIME]},
        {"company": "Examplecomics Ltd", "raw_text": "Comics platform"},  # word boundary
    ],
)
def test_no_flag(overrides: dict[str, Any]) -> None:
    assert apply(make_lead(**overrides)).flags == []


def test_full_time_with_part_time_hint_is_flagged_not_dropped() -> None:
    lead = make_lead(employment=[Employment.FULL_TIME], raw_text="Full-time, part-time considered")
    result = apply(lead)
    assert result.drop_reason is None
    assert result.flags == [Flag.FULL_TIME_MAYBE_PT]


def test_flags_survive_a_drop() -> None:
    result = apply(make_lead(remote=False, raw_text="24/7 on-call, telecom client"))
    assert result.drop_reason is DropReason.NOT_REMOTE
    assert result.flags == [Flag.TELCO_CONFLICT, Flag.ONCALL_24_7]


def test_several_flags_at_once() -> None:
    lead = make_lead(
        company=None,
        employment=[Employment.FULL_TIME, Employment.PART_TIME],
        raw_text="Web3 infra for a mobile operator, 24/7 support",
    )
    result = apply(lead)
    assert set(result.flags) == set(Flag)
    assert result.drop_reason is None
