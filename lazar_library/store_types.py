"""The declarative base and the column types that keep the store's bytes stable.

Every timestamp, date, and enum lives in a TEXT column, and every flag in an INTEGER one. These
types map them to Python values without changing a stored byte, so SQLAlchemy's own DateTime, Enum,
JSON, and Boolean types stay out. A host can declare its own tables on `Base` with them.
"""

import json
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from enum import Enum, StrEnum, auto
from typing import final, override

from sqlalchemy import Dialect, Integer, Text, TextualSelect, text
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import TypeDecorator

from lazar_library.store_errors import StoreUnavailable


def listed(values: Iterable[int] | Iterable[str], kind: Integer | Text) -> TextualSelect:
    """The values as one bound JSON list, to use in `IN`. SQLite limits how many values one
    statement may bind, and a search of many namespaces can name more candidates than that."""
    bound = text("SELECT value FROM json_each(:values)").bindparams(
        values=json.dumps(sorted(values))
    )
    return bound.columns(value=kind)


class Base(DeclarativeBase):
    """The declarative base every mapped store table derives from."""


class UtcMode(Enum):
    """How a `UtcText` column writes an aware datetime."""

    UTC_MICROSECONDS = auto()
    UTC_SECONDS = auto()
    UTC_PLAIN = auto()
    AS_GIVEN_PLAIN = auto()


_WRITERS: dict[UtcMode, Callable[[datetime], str]] = {
    UtcMode.UTC_MICROSECONDS: lambda at: at.astimezone(UTC).isoformat(timespec="microseconds"),
    UtcMode.UTC_SECONDS: lambda at: at.astimezone(UTC).isoformat(timespec="seconds"),
    UtcMode.UTC_PLAIN: lambda at: at.astimezone(UTC).isoformat(),
    UtcMode.AS_GIVEN_PLAIN: lambda at: at.isoformat(),
}


@final
class UtcText(TypeDecorator[datetime]):
    """An aware datetime kept as ISO-8601 text, written the way `mode` says.

    `location` is the stable `table.column` label a read failure names. A naive datetime is
    refused on write, because it would read back as a broken row later."""

    impl = Text
    cache_ok = True

    def __init__(self, mode: UtcMode, location: str) -> None:
        super().__init__()
        self.mode = mode
        self.location = location

    @override
    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if value.utcoffset() is None:
            message = f"{self.location} refuses the naive datetime {value.isoformat()}"
            raise ValueError(message)
        return _WRITERS[self.mode](value)

    @override
    def process_result_value(self, value: str | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as error:
            raise _unreadable(self.location, value) from error
        if parsed.utcoffset() is None:
            raise _unreadable(self.location, value)
        return parsed


def _unreadable(location: str, value: str) -> StoreUnavailable:
    reason = "which is not an ISO-8601 timestamp with a UTC offset. Fix or delete that row."
    return StoreUnavailable(f"{location} holds {value!r}, {reason}")


@final
class IsoDate(TypeDecorator[date]):
    """A calendar date kept as ISO-8601 text, such as `2026-10-08`."""

    impl = Text
    cache_ok = True

    @override
    def process_bind_param(self, value: date | None, dialect: Dialect) -> str | None:
        return None if value is None else value.isoformat()

    @override
    def process_result_value(self, value: str | None, dialect: Dialect) -> date | None:
        return None if value is None else date.fromisoformat(value)


@final
class StrEnumText[E: StrEnum](TypeDecorator[E]):
    """A `StrEnum` member kept as its value, never its name, and read back as the member."""

    impl = Text
    cache_ok = True

    def __init__(self, enum_cls: type[E]) -> None:
        super().__init__()
        self.enum_cls = enum_cls

    @override
    def process_bind_param(self, value: E | None, dialect: Dialect) -> str | None:
        return None if value is None else value.value

    @override
    def process_result_value(self, value: str | None, dialect: Dialect) -> E | None:
        return None if value is None else self.enum_cls(value)


@final
class IntFlag(TypeDecorator[bool]):
    """A flag kept as 0 or 1 in an INTEGER column, as sqlite3 binds a `bool`.

    SQLAlchemy's `Boolean` writes the same bytes, but it compares unequal to the INTEGER column
    the baseline declares, so the schema check would report every flag."""

    impl = Integer
    cache_ok = True

    @override
    def process_bind_param(self, value: bool | None, dialect: Dialect) -> int | None:
        return None if value is None else int(value)

    @override
    def process_result_value(self, value: int | None, dialect: Dialect) -> bool | None:
        return None if value is None else bool(value)
