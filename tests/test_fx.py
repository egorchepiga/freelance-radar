"""ECB rates: XML parsing, conversion, and the file cache with its fallbacks."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from radar.config import FxConfig
from radar.fx import FxProvider, Rates, parse_ecb_xml
from radar.http import FetchError

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
URL = "https://fx.example.com/eurofxref-daily.xml"


def ecb_xml(day: str = "2026-12-04", rates: dict[str, str] | None = None) -> bytes:
    rates = rates if rates is not None else {"USD": "1.0800", "GBP": "0.8300", "CHF": "0.9400"}
    cubes = "\n".join(f'      <Cube currency="{c}" rate="{r}"/>' for c, r in rates.items())
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
    xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
  <gesmes:subject>Reference rates</gesmes:subject>
  <gesmes:Sender><gesmes:name>Test Sender</gesmes:name></gesmes:Sender>
  <Cube>
    <Cube time="{day}">
{cubes}
    </Cube>
  </Cube>
</gesmes:Envelope>
""".encode()


class FakeFetcher:
    def __init__(self, payload: bytes | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[str] = []

    def get_bytes(self, url: str) -> bytes:
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        assert self.payload is not None
        return self.payload


def fx_config(tmp_path: Path, ttl_hours: float = 24.0) -> FxConfig:
    return FxConfig(url=URL, cache_path=tmp_path / "fx.json", ttl_hours=ttl_hours)


def write_cache(
    path: Path, fetched_at: str, day: str = "2026-12-01", rates: dict[str, float] | None = None
) -> None:
    payload = {"fetched_at": fetched_at, "day": day, "rates": rates or {"USD": 1.25}}
    path.write_text(json.dumps(payload), encoding="utf-8")


# --- parsing -------------------------------------------------------------------


def test_parse_ecb_xml() -> None:
    rates = parse_ecb_xml(ecb_xml())
    assert rates.day == date(2026, 12, 4)
    assert rates.per_eur == {"USD": 1.08, "GBP": 0.83, "CHF": 0.94}


def test_parse_ecb_xml_without_currencies() -> None:
    rates = parse_ecb_xml(ecb_xml(rates={}))
    assert rates.per_eur == {}


@pytest.mark.parametrize(
    "payload",
    [
        b"<root/>",
        b'<Envelope xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref"><Cube/></Envelope>',
        ecb_xml().replace(b' rate="1.0800"', b""),  # a Cube without a rate
        ecb_xml(rates={"USD": "n/a"}),
        ecb_xml(day="04.12.2026"),
    ],
)
def test_parse_ecb_xml_rejects_bad_payloads(payload: bytes) -> None:
    with pytest.raises(ValueError, match=r"ECB XML|could not convert|Invalid isoformat"):
        parse_ecb_xml(payload)


# --- conversion ----------------------------------------------------------------

RATES = Rates(day=date(2026, 12, 4), per_eur={"USD": 1.08, "GBP": 0.83})


@pytest.mark.parametrize(
    ("amount", "currency", "expected"),
    [
        (100.0, "EUR", 100.0),
        (100.0, "eur", 100.0),
        (108.0, "USD", 100.0),
        (108.0, "usd", 100.0),
        (108.0, "USDT", 100.0),  # stablecoin alias
        (108.0, "USDC", 100.0),
        (100.0, "EURC", 100.0),
        (83.0, "GBP", 100.0),
        (0.0, "USD", 0.0),
        (100.0, "XYZ", None),  # unknown currency
        (100.0, "RUB", None),  # not published by the ECB
        (100.0, None, None),
    ],
)
def test_to_eur(amount: float, currency: str | None, expected: float | None) -> None:
    result = RATES.to_eur(amount, currency)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_to_eur_with_empty_rates_converts_only_euros() -> None:
    empty = Rates(day=date(2026, 12, 7))
    assert empty.to_eur(50.0, "EUR") == 50.0
    assert empty.to_eur(50.0, "USD") is None


# --- provider and cache ----------------------------------------------------------


@pytest.mark.parametrize("age_hours", [0.0, 1.0, 23.99])
def test_fresh_cache_is_used_without_fetching(tmp_path: Path, age_hours: float) -> None:
    cfg = fx_config(tmp_path)
    write_cache(cfg.cache_path, (NOW - timedelta(hours=age_hours)).isoformat())
    fetcher = FakeFetcher(ecb_xml())
    provider = FxProvider(cfg, fetcher, now=NOW)

    rates = provider.get()

    assert fetcher.calls == []
    assert rates == Rates(day=date(2026, 12, 1), per_eur={"USD": 1.25})
    assert provider.warning is None


@pytest.mark.parametrize("age_hours", [24.0, 25.0, 24 * 7])
def test_stale_cache_triggers_fetch_and_rewrite(tmp_path: Path, age_hours: float) -> None:
    cfg = fx_config(tmp_path)
    write_cache(cfg.cache_path, (NOW - timedelta(hours=age_hours)).isoformat())
    fetcher = FakeFetcher(ecb_xml())
    provider = FxProvider(cfg, fetcher, now=NOW)

    rates = provider.get()

    assert fetcher.calls == [URL]
    assert rates.day == date(2026, 12, 4)
    assert rates.per_eur["USD"] == 1.08
    assert provider.warning is None
    cached = json.loads(cfg.cache_path.read_text(encoding="utf-8"))
    assert cached == {
        "fetched_at": NOW.isoformat(),
        "day": "2026-12-04",
        "rates": {"USD": 1.08, "GBP": 0.83, "CHF": 0.94},
    }


def test_rewritten_cache_is_read_back_on_the_next_run(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path)
    FxProvider(cfg, FakeFetcher(ecb_xml()), now=NOW).get()
    later = FakeFetcher(error=FetchError("must not be called"))
    rates = FxProvider(cfg, later, now=NOW + timedelta(hours=2)).get()
    assert later.calls == []
    assert rates == parse_ecb_xml(ecb_xml())


@pytest.mark.parametrize(
    "fetcher",
    [
        FakeFetcher(error=FetchError("HTTP 503 from fx.example.com")),
        FakeFetcher(b"<not xml"),
        FakeFetcher(b"<root/>"),
    ],
    ids=["fetch-error", "broken-xml", "no-cube"],
)
def test_fetch_failure_falls_back_to_stale_cache(tmp_path: Path, fetcher: FakeFetcher) -> None:
    cfg = fx_config(tmp_path)
    write_cache(cfg.cache_path, (NOW - timedelta(days=3)).isoformat())
    before = cfg.cache_path.read_text(encoding="utf-8")
    provider = FxProvider(cfg, fetcher, now=NOW)

    rates = provider.get()

    assert fetcher.calls == [URL]
    assert rates == Rates(day=date(2026, 12, 1), per_eur={"USD": 1.25})
    assert provider.warning is not None
    assert "using cache from 2026-12-01" in provider.warning
    assert cfg.cache_path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    "cache_content",
    [None, "", "{not json", '{"fetched_at": "2026-12-07T08:00:00+00:00"}', '{"rates": []}'],
    ids=["missing", "empty", "broken-json", "no-rates", "wrong-shape"],
)
def test_no_usable_cache_and_fetch_failure(tmp_path: Path, cache_content: str | None) -> None:
    cfg = fx_config(tmp_path)
    if cache_content is not None:
        cfg.cache_path.write_text(cache_content, encoding="utf-8")
    provider = FxProvider(cfg, FakeFetcher(error=FetchError("timeout")), now=NOW)

    rates = provider.get()

    assert rates == Rates(day=NOW.date())
    assert rates.per_eur == {}
    assert provider.warning is not None
    assert "non-EUR rates not converted" in provider.warning


def test_cache_with_non_numeric_rates_is_ignored(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path)
    cfg.cache_path.write_text(
        json.dumps({"fetched_at": NOW.isoformat(), "day": "2026-12-07", "rates": {"USD": "x"}}),
        encoding="utf-8",
    )
    fetcher = FakeFetcher(ecb_xml())
    rates = FxProvider(cfg, fetcher, now=NOW).get()
    assert fetcher.calls == [URL]
    assert rates.per_eur["USD"] == 1.08


def test_naive_cache_timestamp_is_read_as_utc(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path)
    naive = (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    write_cache(cfg.cache_path, naive)
    fetcher = FakeFetcher(ecb_xml())
    rates = FxProvider(cfg, fetcher, now=NOW).get()
    assert fetcher.calls == []
    assert rates.per_eur == {"USD": 1.25}


def test_use_cache_false_always_fetches(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path)
    write_cache(cfg.cache_path, NOW.isoformat())
    fetcher = FakeFetcher(ecb_xml())
    rates = FxProvider(cfg, fetcher, now=NOW).get(use_cache=False)
    assert fetcher.calls == [URL]
    assert rates.per_eur["USD"] == 1.08


def test_use_cache_false_has_no_fallback(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path)
    write_cache(cfg.cache_path, (NOW - timedelta(days=3)).isoformat())
    provider = FxProvider(cfg, FakeFetcher(error=FetchError("down")), now=NOW)
    assert provider.get(use_cache=False) == Rates(day=NOW.date())
    assert provider.warning is not None


def test_write_cache_false_leaves_no_file(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path)
    FxProvider(cfg, FakeFetcher(ecb_xml()), now=NOW).get(write_cache=False)
    assert not cfg.cache_path.exists()


def test_cache_directory_is_created(tmp_path: Path) -> None:
    cfg = FxConfig(url=URL, cache_path=tmp_path / "data" / "fx.json")
    FxProvider(cfg, FakeFetcher(ecb_xml()), now=NOW).get()
    assert cfg.cache_path.is_file()


def test_unwritable_cache_does_not_break_the_run(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")
    cfg = FxConfig(url=URL, cache_path=blocker / "fx.json")  # parent is a file
    provider = FxProvider(cfg, FakeFetcher(ecb_xml()), now=NOW)
    assert provider.get().per_eur["USD"] == 1.08
    assert provider.warning is None


def test_ttl_is_configurable(tmp_path: Path) -> None:
    cfg = fx_config(tmp_path, ttl_hours=1.0)
    write_cache(cfg.cache_path, (NOW - timedelta(hours=2)).isoformat())
    fetcher = FakeFetcher(ecb_xml())
    FxProvider(cfg, fetcher, now=NOW).get()
    assert fetcher.calls == [URL]
