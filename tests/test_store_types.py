import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_types import IsoDate, StrEnumText, UtcMode, UtcText

STAMPS_SCHEMA = """
CREATE TABLE stamps (
    id INTEGER PRIMARY KEY, micro TEXT, seconds TEXT, plain TEXT, given TEXT, day TEXT, lane TEXT
)
"""
"""Raw DDL, so the test table matches the store's TEXT columns rather than SQLAlchemy's choice."""


RAW_INSERT = """
INSERT INTO stamps (id, micro, seconds, plain, given) VALUES (1, :micro, :seconds, :plain, :given)
"""
"""Row 1 with text written past the column types, as a hand edit or an older writer would."""


class Lane(StrEnum):
    FAST = "fast-lane"
    SLOW = "slow-lane"


class SampleBase(DeclarativeBase):
    """A base of its own, so the sample table never joins the store's metadata."""


class Stamp(SampleBase):
    __tablename__ = "stamps"

    id: Mapped[int] = mapped_column(primary_key=True)
    micro: Mapped[datetime | None] = mapped_column(
        UtcText(UtcMode.UTC_MICROSECONDS, "stamps.micro")
    )
    seconds: Mapped[datetime | None] = mapped_column(UtcText(UtcMode.UTC_SECONDS, "stamps.seconds"))
    plain: Mapped[datetime | None] = mapped_column(UtcText(UtcMode.UTC_PLAIN, "stamps.plain"))
    given: Mapped[datetime | None] = mapped_column(UtcText(UtcMode.AS_GIVEN_PLAIN, "stamps.given"))
    day: Mapped[date | None] = mapped_column(IsoDate())
    lane: Mapped[Lane | None] = mapped_column(StrEnumText(Lane))


@pytest.fixture
def store(tmp_path: Path) -> Path:
    path = tmp_path / "types.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute(STAMPS_SCHEMA)
    return path


@pytest.fixture
def engine(store: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{store}")
    yield engine
    engine.dispose()


def _raw_row(store: Path, row_id: int) -> tuple[str | None, ...]:
    with closing(sqlite3.connect(store)) as connection:
        row: tuple[str | None, ...] = connection.execute(
            "SELECT micro, seconds, plain, given, day, lane FROM stamps WHERE id = ?", (row_id,)
        ).fetchone()
    return row


def _raw_insert(store: Path, *, column: str, text: str) -> None:
    with closing(sqlite3.connect(store)) as connection, connection:
        connection.execute(
            RAW_INSERT, dict.fromkeys(("micro", "seconds", "plain", "given")) | {column: text}
        )


def _save(engine: Engine, stamp: Stamp) -> None:
    with Session(engine) as session, session.begin():
        session.add(stamp)


def test_writes_each_mode_its_own_way(store: Path, engine: Engine) -> None:
    utc = datetime(2026, 10, 17, 7, 20, 21, tzinfo=UTC)
    plus_two = datetime(2026, 10, 17, 9, 20, 21, tzinfo=timezone(timedelta(hours=2)))
    _save(engine, Stamp(id=1, micro=utc, seconds=utc, plain=utc, given=utc))
    _save(engine, Stamp(id=2, micro=plus_two, seconds=plus_two, plain=plus_two, given=plus_two))

    assert _raw_row(store, 1)[:4] == (
        "2026-10-17T07:20:21.000000+00:00",
        "2026-10-17T07:20:21+00:00",
        "2026-10-17T07:20:21+00:00",
        "2026-10-17T07:20:21+00:00",
    )
    assert _raw_row(store, 2)[:4] == (
        "2026-10-17T07:20:21.000000+00:00",
        "2026-10-17T07:20:21+00:00",
        "2026-10-17T07:20:21+00:00",
        "2026-10-17T09:20:21+02:00",
    )


@pytest.mark.parametrize(
    ("column", "text"),
    [
        ("micro", "2026-10-17T07:20:21.000000+00:00"),
        ("micro", "2026-10-17T11:38:27.836569+00:00"),
        ("seconds", "2026-09-26T19:37:49+00:00"),
        ("plain", "2026-10-17T00:00:00+00:00"),
        ("plain", "2026-10-17T11:38:27.836569+00:00"),
        ("given", "2026-10-17T00:00:00+00:00"),
        ("given", "2026-10-17T11:38:27.836569+00:00"),
        ("given", "2026-10-17T09:20:21+02:00"),
    ],
)
def test_round_trips_stored_text_byte_for_byte(
    store: Path, *, engine: Engine, column: str, text: str
) -> None:
    _raw_insert(store, column=column, text=text)
    with Session(engine) as session:
        loaded = session.scalars(select(Stamp).where(Stamp.id == 1)).one()
        at = getattr(loaded, column)
    assert at == datetime.fromisoformat(text)

    _save(engine, Stamp(id=2, **{column: at}))

    assert text in _raw_row(store, 2)


def test_refuses_a_naive_datetime_on_write(engine: Engine) -> None:
    naive = datetime(2026, 10, 17, 7, 20, 21)

    with pytest.raises(StatementError) as failure:
        _save(engine, Stamp(id=1, seconds=naive))

    assert isinstance(failure.value.orig, ValueError)
    assert "stamps.seconds refuses the naive datetime 2026-10-17T07:20:21" in str(failure.value)


@pytest.mark.parametrize("text", ["2026-10-17T07:20:21", "not a timestamp"])
def test_names_the_column_and_value_when_stored_text_is_unreadable(
    store: Path, *, engine: Engine, text: str
) -> None:
    _raw_insert(store, column="seconds", text=text)

    with Session(engine) as session, pytest.raises(StoreUnavailable) as failure:
        session.scalars(select(Stamp)).one()

    assert "stamps.seconds" in str(failure.value)
    assert repr(text) in str(failure.value)


def test_keeps_dates_as_iso_text_and_enums_as_their_values(store: Path, engine: Engine) -> None:
    _save(engine, Stamp(id=1, day=date(2026, 10, 8), lane=Lane.FAST))

    assert _raw_row(store, 1)[4:] == ("2026-10-08", "fast-lane")
    with Session(engine) as session:
        day: date | None = session.scalars(select(Stamp.day)).one()
        lane: Lane | None = session.scalars(select(Stamp.lane)).one()
        empty: datetime | None = session.scalars(select(Stamp.given)).one()
    assert (day, lane, empty) == (date(2026, 10, 8), Lane.FAST, None)
