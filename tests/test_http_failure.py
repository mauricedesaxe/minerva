import socket

import pytest
import requests

from lazar_library.gemini import GeminiClient, ProviderFailure, count_tokens, embed_texts
from lazar_library.http_failure import describe
from lazar_library.http_retry import RetryPolicy

CLOSED_PORT = "http://127.0.0.1:9/api/query"
"""Nothing listens on the discard port, so the connection is refused without leaving the machine."""


def test_gemini_reports_a_broken_download_instead_of_raising_it() -> None:
    attempts: list[str] = []

    def broken_post(url: str, **_: object) -> requests.Response:
        attempts.append(url)
        raise requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead")

    client = GeminiClient(
        "key", post=broken_post, retry=RetryPolicy(max_attempts=2), sleep=lambda _: None
    )
    failure = embed_texts(
        client, "gemini-embedding-001", dims=8, texts=["text"], task_type="RETRIEVAL_DOCUMENT"
    )

    assert isinstance(failure, ProviderFailure)
    assert failure.reason == (
        "Gemini request failed after it was sent: ChunkedEncodingError: Connection broken: "
        + "IncompleteRead. It may have been billed, and a rerun pays again"
    )
    assert failure.retryable
    assert len(attempts) == 1, "a paid call cut off after it was sent is never resent"


def test_a_read_timeout_names_the_host_once() -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port: int = silent.getsockname()[1]
        try:
            _ = requests.get(f"http://127.0.0.1:{port}/", timeout=0.2)
        except requests.RequestException as error:
            described = describe(error)
        else:
            raise AssertionError("a server that never answers cannot succeed")

    assert described.startswith("ReadTimeout reaching 127.0.0.1: Read timed out.")
    assert "ConnectionPool" not in described


@pytest.mark.parametrize("key", [" secret-key", "secret\n-key", "secret-key\u2019"])
def test_a_malformed_api_key_fails_without_being_repeated(key: str) -> None:
    """`requests` quotes the whole header in the error it raises for such a key."""
    client = GeminiClient(key, sleep=lambda _: None)
    failures = (
        count_tokens(client, "gemini-embedding-001", text="text"),
        embed_texts(
            client, "gemini-embedding-001", dims=8, texts=["text"], task_type="RETRIEVAL_DOCUMENT"
        ),
    )
    for failure in failures:
        assert isinstance(failure, ProviderFailure)
        assert not failure.retryable
        assert failure.reason == (
            "Gemini request was not sent: the API key holds a character no key can have"
        )


def test_describing_an_invalid_header_never_repeats_its_value() -> None:
    try:
        _ = requests.get(CLOSED_PORT, headers={"authorization": " Bearer secret-key"}, timeout=1)
    except requests.RequestException as error:
        described = describe(error)
    else:
        raise AssertionError("an invalid header cannot be sent")

    assert "secret-key" not in described
    assert described == "InvalidHeader: a request header has an invalid value"
