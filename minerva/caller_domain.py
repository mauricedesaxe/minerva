"""Pure-Python caller identity and daily Gemini spend primitives.

Shared by the local server file (`minerva/serving/callers.py`, `minerva/serving/spending.py`) and
the Cloudflare D1 server-database adapter (`minerva/d1_server.py`) with zero dependency on
SQLAlchemy, `greenlet`, `fcntl`, or threads.
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Annotated, ClassVar

from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints
from pydantic_core import PydanticCustomError

from minerva.record_domain import LOCAL

CALLER_PREFIX = "lzl_"
"""Lets a secret scanner recognize a token that was pasted where it does not belong."""

NANO = Decimal(1_000_000_000)


class CallerKind(StrEnum):
    PERSON = "person"
    AGENT = "agent"


def _not_the_computer_itself(name: str) -> str:
    if name == LOCAL:
        raise PydanticCustomError("reserved", "this name stands for the store's own computer")
    return name


CallerName = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$", max_length=60),
    AfterValidator(_not_the_computer_itself),
]


class Caller(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    name: str
    kind: CallerKind
    added_at: str
    removed_at: str | None


@dataclass(frozen=True)
class Reserved:
    day: str
    usd: Decimal


def to_nano(usd: Decimal) -> int:
    """Convert USD to integer nanodollars, rounding up so caps never under-count."""
    return int((usd * NANO).to_integral_value(ROUND_CEILING))
