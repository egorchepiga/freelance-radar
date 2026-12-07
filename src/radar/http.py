"""A polite HTTP client: honest User-Agent, robots.txt, per-host rate limit, retries."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Protocol
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from radar.config import HttpConfig

log = logging.getLogger(__name__)

# httpx logs full request URLs at INFO. The Telegram Bot API puts the token in the
# path, so keep httpx quiet unless someone explicitly asks for DEBUG.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_DISALLOW_ALL = ["User-agent: *", "Disallow: /"]


class FetchError(RuntimeError):
    """A source could not be fetched. The message is safe to show in the digest."""


class Fetcher(Protocol):
    def get_bytes(self, url: str) -> bytes: ...


class PoliteClient:
    """Synchronous fetcher used by every collector.

    * At most one request per ``min_interval_s`` to the same host (default 2 s).
    * robots.txt is honoured per RFC 9309: 4xx means "no rules", 5xx or a network
      error means "assume everything is disallowed".
    * 429 and 5xx are retried with backoff, ``Retry-After`` is respected.
    """

    def __init__(
        self,
        cfg: HttpConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = cfg
        self._sleep = sleep
        self._clock = clock
        self._last_request: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._client = httpx.Client(
            headers={"User-Agent": cfg.user_agent, "Accept-Encoding": "gzip, deflate"},
            timeout=cfg.timeout_s,
            follow_redirects=True,
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> PoliteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _throttle(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None:
            wait = self._cfg.min_interval_s - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()

    def _request(
        self, method: str, url: str, *, json: dict[str, object] | None = None
    ) -> httpx.Response:
        host = urlsplit(url).netloc.lower()
        attempt = 0
        while True:
            self._throttle(host)
            try:
                resp = self._client.request(method, url, json=json)
            except httpx.HTTPError as exc:
                if attempt >= self._cfg.retries:
                    raise FetchError(f"{type(exc).__name__} for {host}") from exc
            else:
                if resp.status_code not in _RETRY_STATUSES or attempt >= self._cfg.retries:
                    return resp
                retry_after = resp.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    self._sleep(min(float(retry_after), 60.0))
            attempt += 1
            self._sleep(2.0**attempt)

    def _robots_for(self, scheme: str, host: str) -> RobotFileParser | None:
        """Return parsed rules, or None when the host has no usable robots.txt."""
        key = f"{scheme}://{host}"
        if key in self._robots:
            return self._robots[key]
        parser = RobotFileParser()
        try:
            resp = self._request("GET", f"{key}/robots.txt")
        except FetchError:
            parser.parse(_DISALLOW_ALL)
        else:
            if resp.status_code >= 500:
                parser.parse(_DISALLOW_ALL)
            elif resp.status_code >= 400:
                self._robots[key] = None
                return None
            else:
                parser.parse(resp.text.splitlines())
        self._robots[key] = parser
        return parser

    def allowed(self, url: str) -> bool:
        if not self._cfg.respect_robots:
            return True
        parts = urlsplit(url)
        rules = self._robots_for(parts.scheme, parts.netloc.lower())
        return rules is None or rules.can_fetch(self._cfg.user_agent, url)

    def get_bytes(self, url: str) -> bytes:
        if not self.allowed(url):
            raise FetchError(f"blocked by robots.txt: {urlsplit(url).path}")
        resp = self._request("GET", url)
        if resp.status_code != 200:
            raise FetchError(f"HTTP {resp.status_code} from {urlsplit(url).netloc}")
        return resp.content

    def post_json(self, url: str, payload: dict[str, object]) -> httpx.Response:
        """POST without robots.txt checks; used only for APIs we are a client of."""
        return self._request("POST", url, json=payload)
