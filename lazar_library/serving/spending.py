"""Hold everything the server pays Gemini for in one day (UTC) to one limit.

The most a request can cost is set aside just before it is sent, and given back only when Gemini
cannot have billed it. A crash in between leaves it counted, so the limit can stop too early and
never too late.
"""

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal
from typing import ClassVar

import requests
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from lazar_library.gemini import EMBEDDING_TOKEN_LIMIT, EMBEDDING_USD_PER_MILLION_TOKENS
from lazar_library.http_failure import unsent
from lazar_library.http_provider import ProviderPost, ProviderResponse
from lazar_library.serving.server_file import ServerFile

_NANO = Decimal(1_000_000_000)
_SPEND = """
INSERT INTO spending (day, nano_usd) VALUES (?, ?)
ON CONFLICT (day) DO UPDATE SET nano_usd = nano_usd + excluded.nano_usd
"""
_SPENT = TypeAdapter(tuple[int])


class DailyLimitReached(Exception):
    pass


class ServerStopping(Exception):
    pass


@dataclass(frozen=True)
class Reserved:
    day: str
    usd: Decimal


@dataclass(frozen=True)
class DailyBudget:
    file: ServerFile
    limit: Decimal
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def spent(self) -> Decimal:
        with self.file.read() as rows:
            if rows is None:
                return Decimal(0)
            found = rows.execute(
                "SELECT nano_usd FROM spending WHERE day = ?", (self._today(),)
            ).fetchone()
        return Decimal(_SPENT.validate_python(found)[0]) / _NANO if found else Decimal(0)

    def reserve(self, usd: Decimal, *, up_to: Decimal) -> Reserved | None:
        """None when `usd` would take the day past `up_to`, which is never past the limit."""
        day, wanted = self._today(), _nano(usd)
        most = int(min(up_to, self.limit) * _NANO)
        with self.file.write() as rows:
            found = rows.execute("SELECT nano_usd FROM spending WHERE day = ?", (day,)).fetchone()
            if wanted + (_SPENT.validate_python(found)[0] if found else 0) > most:
                return None
            _ = rows.execute(_SPEND, (day, wanted))
        return Reserved(day, Decimal(wanted) / _NANO)

    def give_back(self, reserved: Reserved) -> None:
        with self.file.write() as rows:
            _ = rows.execute(_SPEND, (reserved.day, -_nano(reserved.usd)))

    def _today(self) -> str:
        return self.now().astimezone(UTC).date().isoformat()


def _nano(usd: Decimal) -> int:
    return int((usd * _NANO).to_integral_value(ROUND_CEILING))


class _Sent(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")


class _Part(_Sent):
    text: str


class _Content(_Sent):
    parts: list[_Part]


def _sha256(content: _Content) -> str:
    return hashlib.sha256("".join(part.text for part in content.parts).encode()).hexdigest()


class _Embedding(_Sent):
    content: _Content


class _Embeddings(_Sent):
    requests: list[_Embedding]


class _Counting(_Sent):
    contents: list[_Content]


class _Counted(_Sent):
    tokens: int = Field(alias="totalTokens")


@dataclass(frozen=True)
class PaidPost:
    """Gemini's `post`, which sets aside what each embedding request costs before it is sent. It
    stands below the client's retries, so each try counts by itself."""

    post: ProviderPost
    budget: DailyBudget
    up_to: Decimal
    stopping: threading.Event = field(default_factory=threading.Event)
    """Once set, no further request is sent, so a run ends soon and pays for nothing more."""
    counted: dict[str, int] = field(default_factory=dict[str, int])
    """The tokens Gemini counted in a text, by the text's hash, as the store keeps them too."""

    def __call__(
        self, url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> ProviderResponse:
        if self.stopping.is_set():
            raise ServerStopping
        if not url.endswith(":batchEmbedContents"):
            response = self.post(url, headers=headers, json=json, timeout=timeout)
            self._remember(json, response)
            return response
        reserved = self.budget.reserve(self._cost(json), up_to=self.up_to)
        if reserved is None:
            raise DailyLimitReached
        try:
            response = self.post(url, headers=headers, json=json, timeout=timeout)
        except (requests.exceptions.InvalidHeader, UnicodeEncodeError):
            self.budget.give_back(reserved)
            raise
        except requests.ConnectionError as error:
            if unsent(error):
                self.budget.give_back(reserved)
            raise
        if response.status_code >= 400:
            self.budget.give_back(reserved)
        return response

    def _remember(self, asked: dict[str, object], response: ProviderResponse) -> None:
        try:
            tokens = _Counted.model_validate(response.json()).tokens
        except ValueError:
            return
        for content in _Counting.model_validate(asked).contents:
            self.counted[_sha256(content)] = tokens

    def _cost(self, asked: dict[str, object]) -> Decimal:
        """A token is never shorter than a byte, and Gemini reads no text past its limit."""
        tokens = 0
        for one in _Embeddings.model_validate(asked).requests:
            size = sum(len(part.text.encode()) for part in one.content.parts)
            most = min(size, EMBEDDING_TOKEN_LIMIT)
            tokens += self.counted.get(_sha256(one.content), most)
        return Decimal(tokens) * Decimal(str(EMBEDDING_USD_PER_MILLION_TOKENS)) / 1_000_000
