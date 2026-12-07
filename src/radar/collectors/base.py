"""Common collector interface.

Every collector is split into a network part (``fetch``) and a pure part (``parse``).
``parse`` is what the tests exercise on saved fixtures; ``collect`` glues them
together and applies the ``since`` cut-off.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from radar.http import Fetcher, FetchError
from radar.models import RawLead


class Collector(ABC):
    type: ClassVar[str]

    def __init__(self, name: str, fetcher: Fetcher) -> None:
        self.name = name
        self._fetcher = fetcher

    @property
    @abstractmethod
    def url(self) -> str:
        """The single URL this collector reads."""

    @abstractmethod
    def parse(self, payload: bytes) -> list[RawLead]:
        """Turn a raw response body into leads. Must not touch the network."""

    def fetch(self) -> bytes:
        return self._fetcher.get_bytes(self.url)

    def collect(self, since: datetime) -> list[RawLead]:
        leads = self.parse(self.fetch())
        return [lead for lead in leads if lead.posted_at is None or lead.posted_at >= since]


class FixtureFetcher:
    """Serves one saved response body regardless of the URL. Used by ``--fixtures``."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def get_bytes(self, url: str) -> bytes:
        try:
            return self._path.read_bytes()
        except OSError as exc:
            raise FetchError(f"fixture {self._path.name} unreadable: {exc.strerror}") from exc
