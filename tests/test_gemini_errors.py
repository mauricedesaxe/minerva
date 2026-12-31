"""A host that calls Gemini itself reads a refusal the way the library does."""

import pytest
import requests

from lazar_library.gemini import (
    DailyQuotaExhausted,
    GeminiFailure,
    RateLimited,
    Rejected,
    Transient,
    classify_error,
    parse_error,
)


def _quota(quota_id: str) -> object:
    return {
        "error": {
            "status": "RESOURCE_EXHAUSTED",
            "message": "slow down",
            "details": [{"violations": [{"quotaId": quota_id}]}, {"retryDelay": "12.5s"}],
        }
    }


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            429,
            _quota("RequestsPerDay"),
            DailyQuotaExhausted(
                "Gemini daily quota RequestsPerDay is exhausted; retry in 0m",
                "RequestsPerDay",
                12.5,
            ),
        ),
        (
            429,
            _quota("RequestsPerMinute"),
            RateLimited("Gemini returned HTTP 429: RESOURCE_EXHAUSTED slow down", 12.5),
        ),
        (503, {"error": {}}, Transient("Gemini returned HTTP 503: no error details")),
        (400, {"unexpected": 1}, Rejected("Gemini returned HTTP 400: no error details")),
    ],
)
def test_an_error_answer_says_whether_and_when_to_retry(
    status: int, *, body: object, expected: GeminiFailure
) -> None:
    assert classify_error(status, parse_error(lambda: body)) == expected


def test_an_error_body_that_is_not_json_is_judged_by_its_status() -> None:
    def read() -> object:
        raise requests.JSONDecodeError("Expecting value", "<html>", 0)

    assert classify_error(502, parse_error(read)) == Transient(
        "Gemini returned HTTP 502: no error details"
    )
