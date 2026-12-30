"""Shared retry policy for external HTTP clients.

Each provider client supplies a classifier that returns `Stop(outcome)` for a success or terminal
failure, or `Retry(failure, retry_after_seconds=...)` for a transient failure. `run_with_retry`
owns attempt counting, exponential backoff with optional jitter, server-requested waits, and
exhaustion reporting.
"""

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import requests

from lazar_library.http_failure import describe

DEFAULT_MAX_RETRY_AFTER_SECONDS = 60.0
"""Cap server-requested waits so a bad header or long outage cannot stall a single CLI run."""


@dataclass(frozen=True)
class RetryPolicy:
    """Retry budget and backoff shape for one external client."""

    max_attempts: int = 4
    base_delay_seconds: float = 1.0
    min_delay_seconds: float = 0.0
    max_delay_seconds: float = 30.0
    max_retry_after_seconds: float = DEFAULT_MAX_RETRY_AFTER_SECONDS
    stop_if_retry_after_exceeds_max: bool = False
    full_jitter: bool = False


@dataclass(frozen=True)
class Retry[E]:
    """A transient failure that may pass on a later attempt."""

    failure: E
    retry_after_seconds: float | None = None


@dataclass(frozen=True)
class Stop[T]:
    """A terminal outcome — either a success or a failure that retrying cannot fix."""

    outcome: T


@dataclass(frozen=True)
class Exhausted[E]:
    """Every attempt returned `Retry`, or a server wait exceeded the policy limit."""

    failure: E
    attempts: int


def parse_retry_after(
    headers: Mapping[str, str],
    *,
    max_seconds: float | None = DEFAULT_MAX_RETRY_AFTER_SECONDS,
    now: Callable[[], datetime] | None = None,
) -> float | None:
    """Read `retry-after-ms` or `retry-after` (seconds or HTTP-date), case-insensitively.

    Returns `None` when absent or malformed. Negative values clamp to 0.0; values above
    `max_seconds` cap at `max_seconds` when a cap is given.
    """
    lowered = {name.lower(): value for name, value in headers.items()}
    raw_ms = lowered.get("retry-after-ms")
    if raw_ms is not None:
        return _cap_wait(_parse_non_negative_float(raw_ms, scale=0.001), max_seconds)
    raw = lowered.get("retry-after")
    if raw is None:
        return None
    seconds = _parse_non_negative_float(raw, scale=1.0)
    if seconds is not None:
        return _cap_wait(seconds, max_seconds)
    return _cap_wait(_parse_http_date(raw, now=now), max_seconds)


def _parse_non_negative_float(raw: str, *, scale: float) -> float | None:
    try:
        value = float(raw.strip()) * scale
    except ValueError:
        return None
    return max(0.0, value)


def _parse_http_date(raw: str, *, now: Callable[[], datetime] | None) -> float | None:
    try:
        target = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    current = now() if now is not None else datetime.now(UTC)
    return max(0.0, (target - current).total_seconds())


def _cap_wait(wait: float | None, max_seconds: float | None) -> float | None:
    if wait is None:
        return None
    return min(wait, max_seconds) if max_seconds is not None else wait


MAYBE_BILLED = "It may have been billed, and a rerun pays again"


def maybe_billed_reason(provider: str, error: requests.RequestException) -> str:
    """Failure line when a paid request failed after bytes may have reached the provider."""
    return f"{provider} request failed after it was sent: {describe(error)}. {MAYBE_BILLED}"


def retry_delay_seconds(
    policy: RetryPolicy,
    attempt: int,
    *,
    retry_after_seconds: float | None = None,
    jitter: Callable[[], float] | None = None,
) -> float | None:
    """Seconds to wait after `attempt` (1-based), or `None` when the server wait exceeds the
    policy's hard limit."""
    if (
        retry_after_seconds is not None
        and policy.stop_if_retry_after_exceeds_max
        and retry_after_seconds > policy.max_retry_after_seconds
    ):
        return None
    backoff = min(policy.max_delay_seconds, policy.base_delay_seconds * 2.0 ** (attempt - 1))
    if jitter is not None:
        backoff *= jitter() if policy.full_jitter else (1.0 + jitter())
    server_wait = (
        min(max(0.0, retry_after_seconds), policy.max_retry_after_seconds)
        if retry_after_seconds is not None
        else 0.0
    )
    return max(policy.min_delay_seconds, server_wait, backoff)


def run_with_retry[T, E](
    policy: RetryPolicy,
    attempt_once: Callable[[], Stop[T] | Retry[E]],
    *,
    sleep: Callable[[float], None] = time.sleep,
    jitter: Callable[[], float] | None = None,
    on_retry: Callable[[int, Retry[E], float], None] | None = None,
) -> T | Exhausted[E]:
    """Run `attempt_once` up to `policy.max_attempts` times until `Stop` or exhaustion."""
    max_attempts = max(1, policy.max_attempts)
    attempt = 1
    while True:
        result = attempt_once()
        if isinstance(result, Stop):
            return result.outcome
        if attempt >= max_attempts:
            return Exhausted(result.failure, attempt)
        delay = retry_delay_seconds(
            policy,
            attempt,
            retry_after_seconds=result.retry_after_seconds,
            jitter=jitter,
        )
        if delay is None:
            return Exhausted(result.failure, attempt)
        if on_retry is not None:
            on_retry(attempt, result, delay)
        sleep(delay)
        attempt += 1
