"""Source collectors. One module per source, all built from the config list."""

from __future__ import annotations

from collections.abc import Callable

from radar.collectors.base import Collector, FixtureFetcher
from radar.collectors.cryptojobslist import CryptoJobsListCollector
from radar.collectors.habr import HabrCollector
from radar.collectors.remoteok import RemoteOKCollector
from radar.collectors.telegram_web import TelegramWebCollector
from radar.collectors.web3career import Web3CareerCollector
from radar.collectors.wwr import WeWorkRemotelyCollector
from radar.config import (
    CryptoJobsListSource,
    HabrSource,
    RemoteOKSource,
    RssSource,
    SourceConfig,
    TelegramWebSource,
    Web3CareerSource,
)
from radar.http import Fetcher

__all__ = ["Collector", "FixtureFetcher", "build_collector", "build_collectors"]


def build_collector(source: SourceConfig, fetcher: Fetcher) -> Collector:
    match source:
        case RemoteOKSource():
            return RemoteOKCollector(source, fetcher)
        case RssSource():
            return WeWorkRemotelyCollector(source, fetcher)
        case Web3CareerSource():
            return Web3CareerCollector(source, fetcher)
        case CryptoJobsListSource():
            return CryptoJobsListCollector(source, fetcher)
        case HabrSource():
            return HabrCollector(source, fetcher)
        case TelegramWebSource():
            return TelegramWebCollector(source, fetcher)


def build_collectors(
    sources: list[SourceConfig], fetcher_for: Callable[[SourceConfig], Fetcher]
) -> list[Collector]:
    return [build_collector(s, fetcher_for(s)) for s in sources if s.enabled]
