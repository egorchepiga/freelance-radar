"""ECB euro reference rates with a one-day file cache.

The ECB publishes ``1 EUR = rate × CUR``. RUB is not published (suspended since
March 2022), so roubles cannot be converted; such leads are dropped by the
sanctions filter anyway.
"""

from __future__ import annotations

import json
import logging
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from radar.config import FxConfig
from radar.http import Fetcher, FetchError

log = logging.getLogger(__name__)

_NS = {"e": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"}
# Stablecoins are quoted as their peg for rate comparison only.
_ALIASES = {"USDT": "USD", "USDC": "USD", "DAI": "USD", "EURC": "EUR"}


@dataclass(frozen=True)
class Rates:
    day: date
    per_eur: dict[str, float] = field(default_factory=dict)

    def to_eur(self, amount: float, currency: str | None) -> float | None:
        """Convert ``amount`` in ``currency`` to EUR; None if the rate is unknown."""
        if currency is None:
            return None
        code = _ALIASES.get(currency.upper(), currency.upper())
        if code == "EUR":
            return amount
        rate = self.per_eur.get(code)
        return amount / rate if rate else None


def parse_ecb_xml(payload: bytes) -> Rates:
    root = ET.fromstring(payload)  # noqa: S314 - fixed trusted source, no DTDs in use
    day_cube = root.find("e:Cube/e:Cube[@time]", _NS)
    if day_cube is None:
        raise ValueError("ECB XML: no dated Cube element")
    try:
        rates = {
            cube.attrib["currency"]: float(cube.attrib["rate"])
            for cube in day_cube.findall("e:Cube[@currency]", _NS)
        }
    except KeyError as exc:
        raise ValueError(f"ECB XML: Cube without {exc}") from exc
    return Rates(day=date.fromisoformat(day_cube.attrib["time"]), per_eur=rates)


class FxProvider:
    """Returns today's rates, using the cache for ``ttl_hours`` and as a fallback."""

    def __init__(self, cfg: FxConfig, fetcher: Fetcher, *, now: datetime | None = None) -> None:
        self._cfg = cfg
        self._fetcher = fetcher
        self._now = now or datetime.now(UTC)
        self.warning: str | None = None

    def _read_cache(self) -> tuple[datetime, Rates] | None:
        try:
            data = json.loads(self._cfg.cache_path.read_text(encoding="utf-8"))
            fetched = datetime.fromisoformat(data["fetched_at"])
            if fetched.tzinfo is None:  # never compare naive with aware datetimes
                fetched = fetched.replace(tzinfo=UTC)
            rates = {str(code): float(rate) for code, rate in dict(data["rates"]).items()}
            return fetched, Rates(day=date.fromisoformat(data["day"]), per_eur=rates)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _write_cache(self, rates: Rates) -> None:
        path: Path = self._cfg.cache_path
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "fetched_at": self._now.isoformat(),
                "day": rates.day.isoformat(),
                "rates": rates.per_eur,
            }
            path.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        except OSError as exc:
            log.warning("fx cache not written: %s", exc)

    def get(self, *, use_cache: bool = True, write_cache: bool = True) -> Rates:
        cached = self._read_cache() if use_cache else None
        if cached and self._now - cached[0] < timedelta(hours=self._cfg.ttl_hours):
            return cached[1]
        try:
            rates = parse_ecb_xml(self._fetcher.get_bytes(self._cfg.url))
        except (FetchError, ValueError, ET.ParseError) as exc:
            if cached:
                self.warning = f"ECB rates unavailable ({exc}); using cache from {cached[1].day}"
                return cached[1]
            self.warning = f"ECB rates unavailable ({exc}); non-EUR rates not converted"
            return Rates(day=self._now.date())
        if write_cache:
            self._write_cache(rates)
        return rates
