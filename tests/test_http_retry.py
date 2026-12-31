"""One retry policy: it honours the wait a server asks for, and caps how often Gemini is asked."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from lazar_library.gemini import GeminiClient, count_tokens
from lazar_library.http_retry import (
    Exhausted,
    Retry,
    RetryPolicy,
    Stop,
    parse_retry_after,
    run_with_retry,
)


def test_parse_retry_after_handles_ms_seconds_http_date_and_caps() -> None:
    now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
    assert parse_retry_after({"Retry-After-Ms": "2500"}) == 2.5
    assert parse_retry_after({"retry-after": "12"}) == 12.0
    assert parse_retry_after({"Retry-After": "120"}, max_seconds=60.0) == 60.0
    assert parse_retry_after({"Retry-After": "-5"}) == 0.0
    assert parse_retry_after({"Retry-After": "not-a-number"}) is None
    assert parse_retry_after({}) is None
    assert (
        parse_retry_after(
            {"Retry-After": "Thu, 24 Dec 2026 12:00:25 GMT"},
            max_seconds=60.0,
            now=lambda: now,
        )
        == 25.0
    )


def test_run_with_retry_honours_server_wait_floor_and_hard_cap() -> None:
    sleeps: list[float] = []
    calls = 0

    def flaky() -> Stop[str] | Retry[str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return Retry("rate limited", retry_after_seconds=12.0)
        if calls == 2:
            return Retry("transient")
        return Stop("ok")

    policy = RetryPolicy(max_attempts=4, base_delay_seconds=1.0, min_delay_seconds=3.0)
    assert run_with_retry(policy, flaky, sleep=sleeps.append) == "ok"
    assert calls == 3
    assert sleeps == [12.0, 3.0]

    stopped_sleeps: list[float] = []
    strict = RetryPolicy(
        max_attempts=4, max_retry_after_seconds=60.0, stop_if_retry_after_exceeds_max=True
    )
    outcome = run_with_retry(
        strict, lambda: Retry("long quota", retry_after_seconds=90.0), sleep=stopped_sleeps.append
    )
    assert outcome == Exhausted("long quota", attempts=1)
    assert stopped_sleeps == []


@dataclass
class _FakeResponse:
    status_code: int
    payload: object
    headers: Mapping[str, str]

    def json(self) -> object:
        return self.payload


def _slow_down_body(retry_delay: str) -> dict[str, object]:
    return {"error": {"message": "slow down", "details": [{"retryDelay": retry_delay}]}}


class _Server:
    """A Gemini stand-in that answers every request the same way and counts them."""

    def __init__(self, status: int, payload: object) -> None:
        self.calls = 0
        self._status = status
        self._payload = payload

    def post(
        self, url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> _FakeResponse:
        del url, headers, json, timeout
        self.calls += 1
        return _FakeResponse(self._status, self._payload, {})


def test_gemini_pins_four_attempts_and_honours_retry_delay() -> None:
    sleeps: list[float] = []
    server = _Server(429, _slow_down_body("15s"))
    client = GeminiClient(api_key="test", post=server.post, sleep=sleeps.append)
    result = count_tokens(client, "gemini-3.6-flash", text="hello")
    assert server.calls == 4
    assert len(sleeps) == 3
    assert all(wait >= 15.0 for wait in sleeps)
    assert not isinstance(result, int)


def test_gemini_does_not_retry_a_rejected_request() -> None:
    rejecting = _Server(400, {"error": {"message": "bad request"}})
    rejected = count_tokens(
        GeminiClient(api_key="test", post=rejecting.post, sleep=lambda _: None), "m", text="x"
    )
    assert rejecting.calls == 1
    assert not isinstance(rejected, int)
    assert not rejected.retryable


def test_gemini_stops_when_the_server_asks_for_a_wait_beyond_the_cap() -> None:
    too_long = _Server(429, _slow_down_body("120s"))
    long_sleeps: list[float] = []
    _ = count_tokens(
        GeminiClient(api_key="test", post=too_long.post, sleep=long_sleeps.append), "m", text="x"
    )
    assert too_long.calls == 1
    assert long_sleeps == []
