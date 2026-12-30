"""A paid Gemini call is never resent once the request may have reached Gemini."""

import socket
from contextlib import closing
from functools import partial

import pytest
import requests
from pydantic import BaseModel

from lazar_library.gemini import (
    GeminiClient,
    Transient,
    count_tokens,
    post_json,
)
from lazar_library.http_retry import RetryPolicy


class _Reply(BaseModel):
    ok: bool


class _Response:
    def __init__(self, status: int, payload: object) -> None:
        self.status_code: int = status
        self._payload: object = payload

    def json(self) -> object:
        return self._payload


class _NotJson(_Response):
    def __init__(self) -> None:
        super().__init__(200, None)

    def json(self) -> object:
        raise requests.JSONDecodeError("Expecting value", "<html>", 0)


class _Post:
    def __init__(self, outcomes: list[_Response | Exception]) -> None:
        self.outcomes: list[_Response | Exception] = outcomes
        self.calls: int = 0

    def __call__(self, url: str, **_: object) -> _Response:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


_ask = partial(
    post_json, model="gemini-x", method="generateContent", body={}, response_model=_Reply
)
"""A paid call."""


def _client(post: _Post) -> GeminiClient:
    return GeminiClient("key", post=post, sleep=lambda _: None, retry=RetryPolicy(max_attempts=9))


def _error(status: int) -> _Response:
    return _Response(status, {"error": {"status": "X", "message": "m"}})


def _connections_queued(listener: socket.socket) -> int:
    """Connections the silent server was sent: each resend opens a new one."""
    listener.settimeout(0.0)
    count = 0
    while True:
        try:
            _ = listener.accept()
        except BlockingIOError:
            return count
        count += 1


def test_a_read_timeout_on_a_real_socket_is_sent_once_and_reported_as_possibly_billed() -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port: int = silent.getsockname()[1]

        def post_to_local(
            url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
        ) -> requests.Response:
            return requests.post(
                f"http://127.0.0.1:{port}/{url[-16:]}", headers=headers, json=json, timeout=timeout
            )

        client = GeminiClient("key", post=post_to_local, sleep=lambda _: None, timeout_seconds=1)
        failure = post_json(client, "m", method="generateContent", body={}, response_model=_Reply)
        sent = _connections_queued(silent)
    assert sent == 1
    assert isinstance(failure, Transient)
    assert failure.after_send
    assert failure.reason.endswith("It may have been billed, and a rerun pays again")


@pytest.mark.parametrize(
    "outcome",
    [
        requests.ReadTimeout("read timed out"),
        requests.exceptions.ChunkedEncodingError("cut"),
        _NotJson(),
    ],
)
def test_any_failure_after_the_request_was_sent_is_not_retried(
    outcome: _Response | Exception,
) -> None:
    post = _Post([outcome, _Response(200, {"ok": True})])
    failure = _ask(_client(post))
    assert post.calls == 1
    assert isinstance(failure, Transient)
    assert failure.after_send


def test_a_free_call_retries_a_cut_off_body() -> None:
    post = _Post(
        [requests.exceptions.ChunkedEncodingError("cut"), _Response(200, {"totalTokens": 7})]
    )
    assert count_tokens(_client(post), "gemini-embedding-001", text="text") == 7
    assert post.calls == 2


def test_a_refused_connection_every_failed_status_and_a_429_are_retried_until_success() -> None:
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    refused = _refused(port)
    post = _Post(
        [
            refused,
            _error(408),
            _error(500),
            _error(502),
            _error(503),
            _error(504),
            _error(429),
            _Response(200, {"ok": True}),
        ]
    )
    assert _ask(_client(post)) == _Reply(ok=True)
    assert post.calls == 8


def _refused(port: int) -> requests.ConnectionError:
    try:
        requests.post(f"http://127.0.0.1:{port}/", timeout=1)
    except requests.ConnectionError as error:
        return error
    raise AssertionError("the port should refuse connections")
