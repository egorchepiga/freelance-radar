"""Collectors parse saved, anonymized responses; no network involved."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from radar.collectors import FixtureFetcher, build_collector
from radar.collectors.base import Collector
from radar.config import (
    CryptoJobsListSource,
    HabrSource,
    RemoteOKSource,
    RssSource,
    SourceConfig,
    TelegramWebSource,
    Web3CareerSource,
)
from radar.models import RatePeriod, RawLead

FIXTURES = Path(__file__).parent / "fixtures"


def _collector(source: SourceConfig, fixture: str) -> Collector:
    return build_collector(source, FixtureFetcher(FIXTURES / fixture))


def _parse(source: SourceConfig, fixture: str) -> list[RawLead]:
    collector = _collector(source, fixture)
    return collector.parse(collector.fetch())


def test_remoteok_skips_legal_notice_and_maps_fields() -> None:
    leads = _parse(RemoteOKSource(name="remoteok", type="remoteok"), "remoteok.json")
    assert len(leads) == 4
    first = leads[0]
    assert first.title == "Part-time Kubernetes Platform Engineer (K3S, Rancher)"
    assert first.company == "Northwind Robotics"
    assert first.url is not None and "remoteok.com" in first.url.lower()  # attribution link
    assert first.posted_at == datetime(2026, 12, 6, 20, 0, tzinfo=UTC)
    assert "<p>" not in first.text and "15-20 hours per week" in first.text
    assert first.salary_min is None  # 0 in the API means "not given"
    salaried = leads[1]
    assert (salaried.salary_min, salaried.salary_max) == (140000, 180000)
    assert salaried.salary_currency == "USD"
    assert salaried.salary_period is RatePeriod.YEAR
    assert salaried.location == "US Only"


def test_wwr_splits_company_and_strips_tracking() -> None:
    leads = _parse(RssSource(name="wwr", type="wwr", url="https://example.com/feed.rss"), "wwr.rss")
    assert len(leads) == 5
    first = leads[0]
    assert (first.company, first.title) == ("Fjord Data", "Freelance Kubernetes Consultant")
    assert (
        first.url
        == "https://weworkremotely.com/remote-jobs/fjord-data-freelance-kubernetes-consultant"
    )
    assert first.employment_hint == "Contract"
    assert first.location == "Europe Only"
    assert first.tags == ("Kubernetes", "Salt", "Ansible", "Linux")
    assert first.posted_at == datetime(2026, 12, 6, 15, 0, tzinfo=UTC)


def test_web3career_merges_rows_with_json_ld() -> None:
    leads = _parse(Web3CareerSource(name="web3", type="web3career"), "web3career.html")
    assert [lead.company for lead in leads] == ["Lumen Protocol", "Anon DAO", "Vector Exchange"]
    first = leads[0]
    assert first.title == "Infrastructure Engineer (Part-time)"  # full title from JSON-LD
    assert (
        first.url == "https://web3.career/infrastructure-engineer-part-time-lumen-protocol/900001"
    )
    assert first.employment_hint == "Part-time"
    assert (first.salary_min, first.salary_max, first.salary_period) == (70, 90, RatePeriod.HOUR)
    assert first.location == "Anywhere"
    assert first.posted_at == datetime(2026, 12, 5, 14, 0, tzinfo=UTC)
    assert leads[1].salary_min is None


def test_web3career_does_not_merge_mismatched_json_ld() -> None:
    html = (FIXTURES / "web3career.html").read_text(encoding="utf-8")
    broken = html.replace('"name": "Lumen Protocol"', '"name": "Somebody Else"')
    collector = build_collector(
        Web3CareerSource(name="web3", type="web3career"), FixtureFetcher(FIXTURES / "x")
    )
    first = collector.parse(broken.encode())[0]
    assert first.title == "Infrastructure Engineer Part time"  # row title, no merge
    assert first.salary_min is None


def test_cryptojobslist_rss() -> None:
    leads = _parse(CryptoJobsListSource(name="cjl", type="cryptojobslist"), "cryptojobslist.rss")
    assert [lead.title for lead in leads] == [
        "Site Reliability Engineer (Contract)",
        "DevOps Engineer",
        "Growth Marketing Lead",
    ]
    first = leads[0]
    assert first.company == "Meridian Chain"
    assert first.posted_at is None  # the feed has no dates
    assert first.tags == ("Remote", "DevOps", "Kubernetes", "Contract", "Part Time")
    assert first.remote_hint is True
    assert first.location == "Remote"
    assert "$65-80/hour" in first.text
    assert first.url == (
        "https://cryptojobslist.com/jobs/site-reliability-engineer-contract-remote-at-meridian-chain"
    )


def test_habr_title_and_company() -> None:
    leads = _parse(HabrSource(name="habr", type="habr"), "habr.rss")
    assert [lead.title for lead in leads] == [
        "DevOps-инженер (Kubernetes)",
        "SRE / DevOps Engineer",
        "Platform Engineer, part-time",
    ]
    assert leads[0].company == "Ромашка Софт"
    assert "₽" in leads[0].text  # salary from the title tail is kept for normalize
    assert leads[0].location is None
    assert leads[0].posted_at == datetime(2026, 12, 6, 11, 0, tzinfo=UTC)
    assert "Kubernetes" in leads[2].tags


def test_telegram_requires_hashtag_and_drops_personal_lines() -> None:
    source = TelegramWebSource(name="tg", type="telegram_web", channel="DevOpsSRE_Jobs")
    leads = _parse(source, "telegram.html")
    assert len(leads) == 5  # the #резюме post is not a job
    first = leads[0]
    assert first.title == "DevOps Engineer (part-time, 15 ч/нед)"
    assert first.company == "Helix Mobility GmbH"
    assert first.url == "https://t.me/DevOpsSRE_Jobs/8001"
    assert "Публикатор" not in first.text and "@example_hr" not in first.text
    assert "55-65 €/час" in first.text
    english = leads[1]
    assert (english.title, english.company) == ("DevOps Engineer", "Harbor Analytics")


def test_telegram_without_hashtag_filter_keeps_everything() -> None:
    source = TelegramWebSource(
        name="tg", type="telegram_web", channel="DevOpsSRE_Jobs", require_hashtag=None
    )
    assert len(_parse(source, "telegram.html")) == 6


def test_collect_applies_since() -> None:
    collector = _collector(RemoteOKSource(name="remoteok", type="remoteok"), "remoteok.json")
    recent = collector.collect(since=datetime(2026, 12, 6, 9, 0, tzinfo=UTC))
    assert [lead.company for lead in recent] == ["Northwind Robotics", "Acme Analytics"]
