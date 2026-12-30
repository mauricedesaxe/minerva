"""Gemini's REST API for embeddings and token counts.

A paid call is never resent once the request may have reached Gemini: a read timeout, a cut-off
body or an unreadable 200 fails at once as possibly billed. A connection error that proves nothing
was sent, a 408, a 429 and a 5xx answer retry, because Gemini does not bill failed requests. A
per-minute quota waits out Gemini's own `retryDelay`. A daily quota stops at once, because no wait
inside one run can beat it.
"""

import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal, TypeAlias, assert_never

import requests
from pydantic import BaseModel, Field, ValidationError

from lazar_library.http_failure import TRANSIENT_REQUEST_ERRORS, describe, unsent
from lazar_library.http_provider import ProviderPost, ProviderResponse
from lazar_library.http_retry import (
    MAYBE_BILLED,
    Exhausted,
    Retry,
    RetryPolicy,
    Stop,
    maybe_billed_reason,
    run_with_retry,
)

GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_EMBEDDING_DIMENSIONS = 768
EMBEDDING_BATCH_SIZE = 100
EMBEDDING_TOKEN_LIMIT = 2048
"""`gemini-embedding-001` embeds the first 2,048 tokens of an input and silently drops the rest."""
EMBEDDING_USD_PER_MILLION_TOKENS = 0.15
"""Gemini's paid-tier input price for `gemini-embedding-001`."""
TaskType = Literal["RETRIEVAL_DOCUMENT", "RETRIEVAL_QUERY"]


@dataclass(frozen=True)
class Transient:
    """A timeout, transport error, 5xx, or malformed envelope that may succeed on retry."""

    reason: str
    after_send: bool = False
    """The request may have reached Gemini and been billed, so `with_retry` never resends it."""


@dataclass(frozen=True)
class RateLimited:
    """A per-minute quota, with the delay Gemini asked for."""

    reason: str
    retry_after_seconds: float


@dataclass(frozen=True)
class DailyQuotaExhausted:
    """A per-day quota. Retrying before the quota resets only spends requests."""

    reason: str
    quota_id: str
    retry_after_seconds: float | None


@dataclass(frozen=True)
class Rejected:
    """Gemini refused the request itself, so the same request cannot succeed."""

    reason: str


GeminiFailure: TypeAlias = Transient | RateLimited | DailyQuotaExhausted | Rejected


@dataclass(frozen=True)
class ProviderFailure:
    """A provider refused or failed a request. `reason` never contains credentials."""

    reason: str
    retryable: bool


def provider_failure(failure: GeminiFailure) -> ProviderFailure:
    """A batch rerun can beat every failure except a request Gemini rejected outright."""
    match failure:
        case (
            Transient(reason=reason)
            | RateLimited(reason=reason)
            | DailyQuotaExhausted(reason=reason)
        ):
            return ProviderFailure(reason, retryable=True)
        case Rejected(reason=reason):
            return ProviderFailure(reason, retryable=False)
        case _:
            assert_never(failure)


DEFAULT_RETRY_POLICY = RetryPolicy(stop_if_retry_after_exceeds_max=True, full_jitter=True)


@dataclass(frozen=True)
class GeminiClient:
    """Gemini REST access. `post` and `sleep` are injectable so tests never touch the network."""

    api_key: str = field(repr=False)
    post: ProviderPost = requests.post
    retry: RetryPolicy = DEFAULT_RETRY_POLICY
    sleep: Callable[[float], None] = time.sleep
    timeout_seconds: int = 120


def embed_texts(
    client: GeminiClient, model: str, *, dims: int, texts: Sequence[str], task_type: TaskType
) -> list[list[float]] | ProviderFailure:
    """Embed up to one batch of texts in a single `batchEmbedContents` call."""
    response = post_json(
        client,
        model,
        method="batchEmbedContents",
        body={
            "requests": [
                {
                    "model": f"models/{model}",
                    "content": {"parts": [{"text": text}]},
                    "outputDimensionality": dims,
                    "taskType": task_type,
                }
                for text in texts
            ]
        },
        response_model=_BatchEmbedResponse,
    )
    if not isinstance(response, _BatchEmbedResponse):
        return provider_failure(response)
    embeddings = response.embeddings
    if len(embeddings) != len(texts) or any(len(item.values) != dims for item in embeddings):
        return ProviderFailure(
            f"Gemini returned {len(embeddings)} embeddings for {len(texts)} texts or wrong sizes",
            retryable=True,
        )
    return [item.values for item in embeddings]


def count_tokens(client: GeminiClient, model: str, *, text: str) -> int | ProviderFailure:
    """Ask `model` how many tokens `text` is. The call is free and the answer never changes."""
    response = post_json(
        client,
        model,
        method="countTokens",
        body={"contents": [{"parts": [{"text": text}]}]},
        response_model=_CountTokensResponse,
        billed=False,
    )
    if not isinstance(response, _CountTokensResponse):
        return provider_failure(response)
    return response.total_tokens


def json_body(response: ProviderResponse) -> object | GeminiFailure:
    try:
        return response.json()
    except requests.JSONDecodeError:
        return Transient("Gemini returned a body that is not JSON")


def post_json[Response: BaseModel](
    client: GeminiClient,
    model: str,
    *,
    method: str,
    body: dict[str, object],
    response_model: type[Response],
    billed: bool = True,
) -> Response | GeminiFailure:
    """POST `body` to `models/{model}:{method}` with retries and parse the success body. A billed
    call is not resent after it may have been sent; a free one retries every transient failure."""
    url = f"{GEMINI_API_URL}/{model}:{method}"
    payload = with_retry(client, lambda: _post_once(client, url, body=body, billed=billed))
    return parse_response(payload, response_model)


def parse_response[Response: BaseModel](
    payload: object | GeminiFailure, response_model: type[Response]
) -> Response | GeminiFailure:
    if isinstance(payload, GeminiFailure):
        return payload
    try:
        return response_model.model_validate(payload)
    except ValidationError as error:
        return Transient(f"Gemini response had an unexpected shape: {error}")


def with_retry(
    client: GeminiClient, attempt_once: Callable[[], object | GeminiFailure]
) -> object | GeminiFailure:
    policy = replace(client.retry, stop_if_retry_after_exceeds_max=True, full_jitter=True)

    def classify() -> Stop[object | GeminiFailure] | Retry[GeminiFailure]:
        outcome = attempt_once()
        if not isinstance(outcome, GeminiFailure):
            return Stop(outcome)
        match outcome:
            case Transient(after_send=True) | DailyQuotaExhausted() | Rejected():
                return Stop(outcome)
            case Transient():
                return Retry(outcome)
            case RateLimited(retry_after_seconds=retry_after):
                return Retry(outcome, retry_after_seconds=retry_after)
            case _:
                assert_never(outcome)

    result = run_with_retry(
        policy, classify, sleep=client.sleep, jitter=secrets.SystemRandom().random
    )
    return result.failure if isinstance(result, Exhausted) else result


def _post_once(
    client: GeminiClient, url: str, *, body: dict[str, object], billed: bool
) -> object | GeminiFailure:
    try:
        response = client.post(
            url,
            headers={"x-goog-api-key": client.api_key, "Content-Type": "application/json"},
            json=body,
            timeout=client.timeout_seconds,
        )
    except (requests.exceptions.InvalidHeader, UnicodeEncodeError):
        # Both errors quote the header, which is the key. The JSON body is ASCII, so it raises neither.
        return Rejected(
            "Gemini request was not sent: the API key holds a character no key can have"
        )
    except TRANSIENT_REQUEST_ERRORS as error:
        if not billed or (isinstance(error, requests.ConnectionError) and unsent(error)):
            return Transient(f"Gemini request failed: {describe(error)}")
        return Transient(maybe_billed_reason("Gemini", error), after_send=True)
    if response.status_code >= 400:
        return _classify_error(response.status_code, _parse_error(response.json))
    parsed = json_body(response)
    if billed and isinstance(parsed, Transient):
        return Transient(f"{parsed.reason}. {MAYBE_BILLED}", after_send=True)
    return parsed


class _QuotaViolation(BaseModel):
    quota_id: str = Field(default="", alias="quotaId")


class _ErrorDetail(BaseModel):
    retry_delay: str | None = Field(default=None, alias="retryDelay")
    violations: list[_QuotaViolation] = Field(default_factory=list)


class _GeminiError(BaseModel):
    message: str = ""
    status: str = ""
    details: list[_ErrorDetail] = Field(default_factory=list)


class _GeminiErrorEnvelope(BaseModel):
    error: _GeminiError


def _parse_error(read_json: Callable[[], object]) -> _GeminiError:
    try:
        return _GeminiErrorEnvelope.model_validate(read_json()).error
    except (requests.JSONDecodeError, ValidationError):
        return _GeminiError()


def _classify_error(status: int, error: _GeminiError) -> GeminiFailure:
    reason = f"Gemini returned HTTP {status}: {_error_message(error)}"
    retry_after = _server_retry_delay(error)
    if status == 429:
        daily_quota = _daily_quota_id(error)
        if daily_quota is not None:
            return DailyQuotaExhausted(
                f"Gemini daily quota {daily_quota} is exhausted; "
                f"retry in {_format_wait(retry_after)}",
                daily_quota,
                retry_after,
            )
        if retry_after is not None:
            return RateLimited(reason, retry_after)
    if status in (408, 429) or status >= 500:
        return Transient(reason)
    return Rejected(reason)


def _error_message(error: _GeminiError) -> str:
    return f"{error.status} {error.message}".strip() or "no error details"


def _daily_quota_id(error: _GeminiError) -> str | None:
    for detail in error.details:
        for violation in detail.violations:
            if "PerDay" in violation.quota_id:
                return violation.quota_id
    return None


def _server_retry_delay(error: _GeminiError) -> float | None:
    """Read `RetryInfo.retryDelay`, a protobuf Duration rendered as a string like "12.5s"."""
    for detail in error.details:
        if detail.retry_delay is None:
            continue
        try:
            return float(detail.retry_delay.removesuffix("s"))
        except ValueError:
            return None
    return None


def _format_wait(seconds: float | None) -> str:
    if seconds is None:
        return "a few hours (Gemini sent no retry delay)"
    hours, remainder = divmod(round(seconds), 3600)
    minutes = remainder // 60
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


class _Embedding(BaseModel):
    values: list[float]


class _BatchEmbedResponse(BaseModel):
    embeddings: list[_Embedding]


class _CountTokensResponse(BaseModel):
    total_tokens: int = Field(alias="totalTokens")
