"""Describe a failed HTTP request so its message names the host and the real cause.

`requests` wraps the cause that matters (a refused connection, a failed DNS lookup, a timeout) two
or three exceptions deep, so its class name alone reads the same for every one of them.
"""

import re
from urllib.parse import urlsplit

import requests
from urllib3.exceptions import ConnectTimeoutError, MaxRetryError, NewConnectionError

CONNECTION_PREFIX = re.compile(r"^<?\w*Connection(?:Pool)?\([^)]*\)(?: at 0x[0-9a-f]+>)?: ")
"""urllib3 prefixes its messages with the connection or pool, which says nothing the host doesn't."""

TRANSIENT_REQUEST_ERRORS = (
    requests.ConnectionError,
    requests.Timeout,
    requests.exceptions.ChunkedEncodingError,
    requests.exceptions.ContentDecodingError,
)
"""Failures a retry can fix. An `InvalidHeader` is not one, and its message echoes the header value,
which for Gemini is the API key, so a client has to catch it apart."""

MAX_DEPTH = 8


def unsent(error: requests.ConnectionError) -> bool:
    """requests wraps urllib3's reason. A connect timeout, a refused connection and a failed name
    lookup all happen before any byte of the request is written, so a paid call can retry them."""
    if isinstance(error, requests.ConnectTimeout):
        return True
    cause: object = error.args[0] if error.args else None
    reason = cause.reason if isinstance(cause, MaxRetryError) else cause
    return isinstance(reason, NewConnectionError | ConnectTimeoutError)


def describe(error: requests.RequestException) -> str:
    """For example `ProxyError reaching api.example.com: Failed to establish a new connection:
    [Errno 61] Connection refused`. An invalid header's own message echoes the value, which can be
    an API key, so it is never repeated."""
    host = _host(error)
    reached = f" reaching {host}" if host else ""
    if isinstance(error, requests.exceptions.InvalidHeader):
        return f"InvalidHeader{reached}: a request header has an invalid value"
    return f"{type(error).__name__}{reached}: {_detail(_innermost(error))}"


def _host(error: requests.RequestException) -> str | None:
    request = error.request
    if request is None or not request.url:
        return None
    url = request.url if isinstance(request.url, str) else request.url.decode()
    return urlsplit(url).hostname


def _innermost(error: BaseException) -> BaseException:
    cause = error
    for _ in range(MAX_DEPTH):
        nested = cause.reason if isinstance(cause, MaxRetryError) else _nested_arg(cause)
        if nested is None:
            return cause
        cause = nested
    return cause


def _nested_arg(error: BaseException) -> BaseException | None:
    nested = [arg for arg in error.args if isinstance(arg, BaseException)]
    return nested[-1] if nested else None


def _detail(cause: BaseException) -> str:
    messages = [arg for arg in cause.args if isinstance(arg, str)]
    message = messages[-1] if messages else str(cause)
    return CONNECTION_PREFIX.sub("", message) or type(cause).__name__
