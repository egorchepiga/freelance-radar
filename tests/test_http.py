"""PoliteClient: robots.txt, per-host throttle, retries, honest User-Agent."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from radar.config import HttpConfig
from radar.http import FetchError, PoliteClient

UA = "freelance-radar/test (+https://example.com)"


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _client(
    handler: Callable[[httpx.Request], httpx.Response], time: FakeTime, **cfg: object
) -> PoliteClient:
    return PoliteClient(
        HttpConfig(user_agent=UA, **cfg),
        transport=httpx.MockTransport(handler),
        sleep=time.sleep,
        clock=time.clock,
    )


def test_user_agent_and_robots_allow() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, content=b"ok")

    with _client(handler, FakeTime()) as client:
        assert client.get_bytes("https://jobs.example.com/feed") == b"ok"
    assert all(r.headers["User-Agent"] == UA for r in seen)


@pytest.mark.parametrize(
    ("status", "body", "allowed"),
    [
        (200, "User-agent: *\nDisallow: /feed\n", False),
        (404, "", True),  # RFC 9309: unavailable robots.txt means no restrictions
        (503, "", False),  # unreachable means "assume everything is disallowed"
    ],
)
def test_robots_rules(status: int, body: str, allowed: bool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(status, text=body)
        return httpx.Response(200, content=b"ok")

    with _client(handler, FakeTime(), retries=0) as client:
        if allowed:
            assert client.get_bytes("https://jobs.example.com/feed") == b"ok"
        else:
            with pytest.raises(FetchError, match=r"robots.txt"):
                client.get_bytes("https://jobs.example.com/feed")


def test_same_host_is_throttled_to_two_seconds() -> None:
    time = FakeTime()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404 if request.url.path == "/robots.txt" else 200, content=b"ok")

    with _client(handler, time) as client:
        client.get_bytes("https://jobs.example.com/a")
        client.get_bytes("https://jobs.example.com/b")
        client.get_bytes("https://other.example.org/c")
    # robots.txt + /a + /b on one host: two waits of 2 s; the other host waits only for itself.
    assert time.sleeps.count(2.0) == 3
    assert all(s <= 2.0 for s in time.sleeps)


def test_min_interval_below_two_seconds_is_rejected() -> None:
    with pytest.raises(ValueError):
        HttpConfig(min_interval_s=0.5)


def test_retries_then_succeeds() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] < 3 else httpx.Response(200, content=b"ok")

    with _client(handler, FakeTime(), retries=2) as client:
        assert client.get_bytes("https://jobs.example.com/feed") == b"ok"
    assert calls["n"] == 3


def test_non_200_is_a_fetch_error_without_url_query() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404 if request.url.path == "/robots.txt" else 403)

    with (
        _client(handler, FakeTime()) as client,
        pytest.raises(FetchError, match=r"HTTP 403 from jobs.example.com"),
    ):
        client.get_bytes("https://jobs.example.com/feed?secret=1")
