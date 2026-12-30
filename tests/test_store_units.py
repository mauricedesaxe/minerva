"""Write units, the guard on writes outside them, and the one pinned connection."""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import Engine, event, text
from sqlalchemy.exc import IntegrityError, PendingRollbackError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from lazar_library.store import DB_FILE, open_session, run, write, write_unit_open
from tests.host import (
    CHANNEL_IDS,
    CHANNEL_INSERT,
    LEGACY_VERSION,
    READER,
    driver_connection,
    insert,
    open_reader,
)


def test_commits_a_unit_that_other_connections_read_through_and_see_after(tmp_path: Path) -> None:
    with (
        open_reader(tmp_path) as store,
        closing(sqlite3.connect(tmp_path / DB_FILE)) as other,
    ):
        session = store.session
        assert session.scalars(CHANNEL_IDS).all() == []
        with write(session):
            insert(session, "C1")
            assert driver_connection(session).in_transaction
            assert write_unit_open(session)
            assert other.execute("SELECT COUNT(*) FROM channels").fetchone() == (0,)
        assert not driver_connection(session).in_transaction
        assert not write_unit_open(session)
        assert session.scalars(CHANNEL_IDS).all() == ["C1"]
        assert other.execute("SELECT COUNT(*) FROM channels").fetchone() == (1,)


def test_a_unit_holds_the_write_lock_so_another_writer_waits_then_fails_busy(
    tmp_path: Path,
) -> None:
    with (
        open_reader(tmp_path) as store,
        closing(sqlite3.connect(tmp_path / DB_FILE)) as other,
    ):
        _ = other.execute("PRAGMA busy_timeout = 100")
        with write(store.session):
            started = time.monotonic()
            with pytest.raises(sqlite3.OperationalError) as busy:
                _ = other.execute("BEGIN IMMEDIATE")
            assert busy.value.sqlite_errorname == "SQLITE_BUSY"
            assert time.monotonic() - started >= 0.1
            insert(store.session, "C1")
        _ = other.execute("BEGIN IMMEDIATE")
        _ = other.execute("ROLLBACK")


def test_rolls_back_a_failed_unit_and_runs_the_next_one_on_the_same_session(
    tmp_path: Path,
) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        with pytest.raises(ValueError, match="boom"), write(session):
            insert(session, "C1")
            raise ValueError("boom")
        assert not driver_connection(session).in_transaction
        assert not write_unit_open(session)

        with write(session):
            insert(session, "C2")
        assert session.scalars(CHANNEL_IDS).all() == ["C2"]


def test_commits_three_units_in_a_row(tmp_path: Path) -> None:
    with (
        open_reader(tmp_path) as store,
        closing(sqlite3.connect(tmp_path / DB_FILE)) as other,
    ):
        for n in range(3):
            with write(store.session):
                insert(store.session, f"C{n}")
            assert other.execute("SELECT COUNT(*) FROM channels").fetchone() == (n + 1,)


def test_a_nested_unit_joins_the_outer_one_and_an_inner_failure_rolls_back_both(
    tmp_path: Path,
) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        with write(session):
            insert(session, "C1")
            with write(session):
                insert(session, "C2")
            assert driver_connection(session).in_transaction
            assert write_unit_open(session)
        assert session.scalars(CHANNEL_IDS).all() == ["C1", "C2"]

        with pytest.raises(ValueError, match="inner"), write(session):
            insert(session, "C3")
            with write(session):
                insert(session, "C4")
                raise ValueError("inner")
        assert session.scalars(CHANNEL_IDS).all() == ["C1", "C2"]
        assert not driver_connection(session).in_transaction


class _TestBase(DeclarativeBase):
    pass


class _Channel(_TestBase):
    __tablename__ = "channels"
    channel_id: Mapped[str] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column()
    followed_at: Mapped[str] = mapped_column()


WRITES_OUTSIDE_A_UNIT = (
    "INSERT INTO channels VALUES ('W', 'A', '2026-10-17')",
    "UPDATE channels SET title = 'B'",
    "DELETE FROM channels",
    "REPLACE INTO channels VALUES ('W', 'A', '2026-10-17')",
    "-- a note\nINSERT INTO channels VALUES ('W', 'A', '2026-10-17')",
    "WITH x AS (SELECT 1) INSERT INTO channels SELECT 'W', 'A', '2026' FROM x",
    "PRAGMA user_version = 999",
    "PRAGMA query_only = ON",
)


def test_refuses_every_write_outside_a_unit_and_keeps_reads_working(tmp_path: Path) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        for statement in WRITES_OUTSIDE_A_UNIT:
            with pytest.raises(RuntimeError, match="write outside a write unit"):
                _ = session.execute(text(statement))
        with pytest.raises(RuntimeError, match="write outside a write unit"):
            _ = session.execute(CHANNEL_INSERT, [{"id": "A"}, {"id": "B"}])

        with write(session):
            insert(session, "C1")
        with pytest.raises(RuntimeError, match="write outside a write unit"):
            insert(session, "C2")

        session.add(_Channel(channel_id="C3", title="A", followed_at="t"))
        with pytest.raises(RuntimeError, match="write outside a write unit"):
            session.flush()
        session.rollback()

        assert session.scalars(CHANNEL_IDS).all() == ["C1"]
        assert session.execute(text("PRAGMA user_version")).scalar() == LEGACY_VERSION
        assert session.execute(text("PRAGMA table_info(channels)")).first() is not None
        assert session.execute(text("PRAGMA query_only")).scalar() == 0


UNION_READ = text("SELECT channel_id AS id FROM channels UNION ALL SELECT url AS id FROM articles")
"""A read whose second arm opens its table only after the first arm is exhausted."""


def test_reads_a_union_all_whole_and_while_other_reads_run_between_fetches(
    tmp_path: Path,
) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        with write(session):
            insert(session, "C1")
            insert(session, "C2")
            _ = session.execute(text("INSERT INTO articles VALUES ('https://example.com/1', 'A')"))

        assert list(session.execute(UNION_READ).scalars()) == ["C1", "C2", "https://example.com/1"]

        seen: list[str] = []
        for (value,) in session.execute(UNION_READ):
            seen.append(value)
            assert session.execute(text("SELECT COUNT(*) FROM channels")).scalar() == 2
            assert len(session.scalars(CHANNEL_IDS).all()) == 2
        assert seen == ["C1", "C2", "https://example.com/1"]

        outer = session.execute(text("SELECT channel_id FROM channels ORDER BY 1"))
        first = outer.fetchone()
        assert first is not None
        assert list(session.execute(UNION_READ).scalars()) == ["C1", "C2", "https://example.com/1"]
        assert [row[0] for row in outer.fetchall()] == ["C2"]


CORRELATED_READ = text("""
    SELECT channel_id FROM channels AS c WHERE followed_at =
        (SELECT max(followed_at) FROM channels WHERE channel_id = c.channel_id) ORDER BY 1
""")
"""A read that reopens its table once per outer row."""


def test_reads_every_row_of_a_correlated_subquery_inside_and_outside_a_unit(
    tmp_path: Path,
) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        with write(session):
            for channel_id in ("C1", "C2", "C3"):
                insert(session, channel_id)
            inside = list(session.execute(CORRELATED_READ).scalars())

        outside = list(session.execute(CORRELATED_READ).scalars())
        assert inside == outside == ["C1", "C2", "C3"]


def test_shares_one_driver_connection_that_never_reconnects_and_closes_on_exit(
    tmp_path: Path,
) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        driver = driver_connection(session)
        assert driver_connection(session) is driver
        _ = session.execute(text("SELECT 1"))

        session.connection().invalidate()
        with pytest.raises(PendingRollbackError):
            _ = session.execute(text("SELECT 1"))
        session.rollback()
        with pytest.raises(RuntimeError, match="invalidated"):
            _ = session.execute(text("SELECT 1"))

    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        _ = driver.execute("SELECT 1")

    with open_reader(tmp_path) as store:
        driver = driver_connection(store.session)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        _ = driver.execute("SELECT 1")


def test_runs_after_write_after_a_committed_unit_and_not_after_a_rollback_or_reads(
    tmp_path: Path,
) -> None:
    calls: list[Path] = []

    with (
        open_session(tmp_path, schema=READER, after_write=calls.append) as store,
        write(store.session),
    ):
        insert(store.session, "C1")
    assert calls == [tmp_path]

    with (
        open_session(tmp_path, schema=READER, after_write=calls.append) as store,
        pytest.raises(ValueError, match="boom"),
        write(store.session),
    ):
        insert(store.session, "C2")
        raise ValueError("boom")
    assert calls == [tmp_path]

    with open_session(tmp_path, schema=READER, after_write=calls.append) as store:
        with pytest.raises(IntegrityError), write(store.session):
            insert(store.session, "C3")
            insert(store.session, "C3")
        with write(store.session):
            insert(store.session, "C4")
    assert calls == [tmp_path, tmp_path]

    with open_session(tmp_path, schema=READER, after_write=calls.append) as store:
        assert store.session.scalars(CHANNEL_IDS).all() == ["C1", "C4"]
    assert calls == [tmp_path, tmp_path]


def test_run_reports_a_wrapped_store_failure_in_one_line_and_reraises_bugs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def busy() -> int:
        with (
            open_reader(tmp_path) as store,
            closing(sqlite3.connect(tmp_path / DB_FILE)) as other,
        ):
            _ = driver_connection(store.session).execute("PRAGMA busy_timeout = 50")
            _ = other.execute("BEGIN IMMEDIATE")
            with write(store.session):
                insert(store.session, "C1")
        return 0

    assert run(busy) == 1
    error = capsys.readouterr().err
    assert error.startswith("Error: another process holds the store's write lock.")
    assert "SQLITE_BUSY: database is locked" in error
    assert error.count("\n") == 1

    def duplicate() -> int:
        with open_reader(tmp_path) as store, write(store.session):
            insert(store.session, "C1")
            insert(store.session, "C1")
        return 0

    with pytest.raises(IntegrityError):
        _ = run(duplicate)

    def outside_a_unit() -> int:
        with open_reader(tmp_path) as store:
            insert(store.session, "C1")
        return 0

    with pytest.raises(RuntimeError, match="write outside a write unit"):
        _ = run(outside_a_unit)

    def read_only() -> int:
        (tmp_path / DB_FILE).chmod(0o444)
        with open_reader(tmp_path) as store, write(store.session):
            insert(store.session, "C1")
        return 0

    assert run(read_only) == 1
    error = capsys.readouterr().err
    assert error.startswith("Error: the store is read-only (SQLITE_READONLY")
    assert error.count("\n") == 1


def test_two_engines_in_two_threads_keep_independent_guards_and_units(tmp_path: Path) -> None:
    with open_reader(tmp_path):
        pass
    first_in_unit = threading.Event()
    second_checked = threading.Event()

    def first() -> list[str]:
        with open_reader(tmp_path) as store:
            with write(store.session):
                insert(store.session, "A")
                first_in_unit.set()
                assert second_checked.wait(5)
            with pytest.raises(RuntimeError, match="write outside a write unit"):
                insert(store.session, "A2")
            return list(store.session.scalars(CHANNEL_IDS))

    def second() -> list[str]:
        assert first_in_unit.wait(5)
        with open_reader(tmp_path) as store:
            with pytest.raises(RuntimeError, match="write outside a write unit"):
                insert(store.session, "B")
            assert store.session.scalars(CHANNEL_IDS).all() == []
            second_checked.set()
            with write(store.session):
                insert(store.session, "B")
            return list(store.session.scalars(CHANNEL_IDS))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_run, second_run = pool.submit(first), pool.submit(second)
        assert second_run.result(timeout=10) == ["A", "B"]
        assert first_run.result(timeout=10) in (["A"], ["A", "B"])


def test_a_keyboard_interrupt_inside_a_unit_escapes_as_itself(tmp_path: Path) -> None:
    def interrupt(_cursor: object, statement: str, *_: object) -> None:
        if "INSERT" in statement:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt), open_reader(tmp_path) as store:
        engine = store.session.connection().engine
        assert isinstance(engine, Engine)
        event.listen(engine, "do_execute", interrupt)
        with write(store.session):
            insert(store.session, "C1")
