"""Opening a store that must already be at the host's head, for a host that runs its own migrations
and must never have a store created or migrated behind its back."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from lazar_library.store import DB_FILE, open_current_session, open_session, run, write
from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import BASELINE, Schema
from tests.host import (
    CHANNEL_IDS,
    FIRST_CHANNEL,
    FIRST_VERSION,
    LEGACY_VERSION,
    READER,
    build,
    insert,
    open_reader,
)

FIRST_REVISION = Schema(READER.migrations, "reader_0001", legacy_version=LEGACY_VERSION)


def _rollback_journal(data_dir: Path) -> None:
    """A store as a program that never turned on WAL leaves it. Turning WAL on rewrites the file's
    header, so a refused store that was opened too far would show in its bytes."""
    with closing(sqlite3.connect(data_dir / DB_FILE, autocommit=True)) as raw:
        _ = raw.execute("PRAGMA journal_mode = DELETE")


def _at(schema: Schema) -> Callable[[Path], None]:
    def make(data_dir: Path) -> None:
        with open_session(data_dir, schema=schema):
            pass
        _rollback_journal(data_dir)

    return make


def _at_head_in_wal(data_dir: Path) -> None:
    with open_reader(data_dir) as store, write(store.session):
        insert(store.session, "C1")


def _not_a_database(data_dir: Path) -> None:
    _ = (data_dir / DB_FILE).write_bytes(b"not a database " * 64)


class Start(NamedTuple):
    name: str
    make: Callable[[Path], None]


REFUSED = (
    Start("no-data-dir", lambda data_dir: data_dir.rmdir()),
    Start("no-file", lambda _data_dir: None),
    Start("empty-file", lambda data_dir: (data_dir / DB_FILE).touch()),
    Start("not-a-database", _not_a_database),
    Start(
        "empty-database",
        lambda data_dir: build(data_dir, "CREATE TABLE gone (id INTEGER)", "DROP TABLE gone"),
    ),
    Start(
        "unversioned",
        lambda data_dir: build(data_dir, "CREATE TABLE items (id INTEGER)"),
    ),
    Start(
        "legacy-version",
        lambda data_dir: build(data_dir, *FIRST_VERSION, FIRST_CHANNEL),
    ),
    Start(
        "newer-legacy-version",
        lambda data_dir: build(data_dir, "PRAGMA user_version = 3"),
    ),
    Start("first-revision", _at(FIRST_REVISION)),
    Start("other-programs-head", _at(BASELINE)),
    Start(
        "newer-revision",
        lambda data_dir: build(
            data_dir,
            "CREATE TABLE alembic_version (version_num TEXT)",
            "INSERT INTO alembic_version VALUES ('reader_0004')",
        ),
    ),
)
"""Stores not at the reader's head, from no file at all to a newer program's."""

CURRENT = (
    Start("head-rollback-journal", _at(READER)),
    Start("head-wal", _at_head_in_wal),
)


class Body(NamedTuple):
    name: str
    run: Callable[[Session], None]
    writes: bool


class _Stop(Exception):
    pass


def _write(session: Session) -> None:
    with write(session):
        insert(session, "C9")


def _failed_write(session: Session) -> None:
    with pytest.raises(_Stop), write(session):
        insert(session, "C9")
        raise _Stop


def _read(session: Session) -> None:
    _ = session.scalars(CHANNEL_IDS).all()


BODIES = (
    Body("nothing", lambda _session: None, writes=False),
    Body("read", _read, writes=False),
    Body("write", _write, writes=True),
    Body("failed-write", _failed_write, writes=False),
)


class Shape(NamedTuple):
    """What decides whether a store was created or migrated: its schema and versions. Read with
    the plain `sqlite3` module, never with the code under test."""

    user_version: int
    objects: tuple[tuple[str, str, str | None], ...]
    revisions: tuple[str, ...]
    channels: int


def _shape(path: Path) -> Shape | bytes | None:
    """None for a missing file. A file that is no store is kept as its bytes."""
    if not path.is_file():
        return None
    data = path.read_bytes()
    if not data.startswith(b"SQLite format 3\x00"):
        return data
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as raw:
        [user_version] = raw.execute("PRAGMA user_version").fetchone()
        objects = raw.execute("SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2").fetchall()
        names = {name for _kind, name, _sql in objects}
        revisions = (
            raw.execute("SELECT version_num FROM alembic_version ORDER BY 1").fetchall()
            if "alembic_version" in names
            else []
        )
        channels = (
            raw.execute("SELECT COUNT(*) FROM channels").fetchone()[0] if "channels" in names else 0
        )
    return Shape(
        user_version, tuple(objects), tuple(revision for (revision,) in revisions), channels
    )


def _bytes(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _start(tmp_path: Path, start: Start) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    start.make(data_dir)
    return data_dir


def _opened(data_dir: Path, *, body: Body, written: list[Path]) -> bool:
    try:
        with open_current_session(data_dir, schema=READER, after_write=written.append) as store:
            body.run(store.session)
    except (StoreUnavailable, DBAPIError):
        return False
    return True


# Together, the two bounded checks below run every start by every session body for the rule a host
# that runs its own migrations relies on: a session opened this way never creates or migrates a
# store.


@pytest.mark.parametrize("body", BODIES, ids=[body.name for body in BODIES])
@pytest.mark.parametrize("start", REFUSED, ids=[start.name for start in REFUSED])
def test_a_store_not_at_the_head_is_refused_and_left_byte_for_byte(
    tmp_path: Path, *, start: Start, body: Body
) -> None:
    data_dir = _start(tmp_path, start)
    path = data_dir / DB_FILE
    before = (_shape(path), _bytes(path))
    written: list[Path] = []

    assert not _opened(data_dir, body=body, written=written)

    assert (_shape(path), _bytes(path)) == before
    assert data_dir.is_dir() == (start.name != "no-data-dir")
    assert written == []


@pytest.mark.parametrize("body", BODIES, ids=[body.name for body in BODIES])
@pytest.mark.parametrize("start", CURRENT, ids=[start.name for start in CURRENT])
def test_a_session_on_a_store_at_the_head_keeps_its_schema_and_says_whether_it_wrote(
    tmp_path: Path, *, start: Start, body: Body
) -> None:
    data_dir = _start(tmp_path, start)
    path = data_dir / DB_FILE
    before = _shape(path)
    assert isinstance(before, Shape)
    written: list[Path] = []

    assert _opened(data_dir, body=body, written=written)

    assert _shape(path) == before._replace(channels=before.channels + body.writes)
    assert written == ([data_dir] if body.writes else [])


def test_a_refusal_says_what_the_store_is_and_what_it_must_be(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def open_current() -> int:
        with open_current_session(tmp_path, schema=READER):
            pass
        return 0

    assert run(open_current) == 1
    assert capsys.readouterr().err == f"Error: no store at {tmp_path / DB_FILE}.\n"

    _at(FIRST_REVISION)(tmp_path)
    assert run(open_current) == 1
    assert capsys.readouterr().err == (
        f"Error: the store must already be at revision {READER.head}, and is at Alembic revision "
        + "reader_0001. Migrate it with the program that owns it.\n"
    )
