"""Opening a store: the default tables, a host's own schema, and every store it must refuse."""

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from lazar_library.store import (
    DB_FILE,
    adopt,
    adopt_file,
    copy_committed,
    open_session,
    run,
    write,
)
from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import BASELINE, Schema
from lazar_library.store_upgrade import migration_connection
from tests.host import (
    CHANNEL_IDS,
    FIRST_CHANNEL,
    FIRST_VERSION,
    LEGACY_VERSION,
    READER,
    build,
    insert,
    open_reader,
    snapshot,
)

LIBRARY_TABLES = {
    "index_chunks",
    "index_resets",
    "record_tags",
    "record_versions",
    "records",
    "requests",
    "search_chunks",
    "search_vectors",
    "token_counts",
}


def tables(session: Session) -> set[str]:
    rows = session.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))
    return set(rows.scalars())


def open_and_close(data_dir: Path, schema: Schema = BASELINE) -> int:
    """What a command's `main` does first: open the store in its data dir, then exit 0."""
    with open_session(data_dir, schema=schema):
        pass
    return 0


def test_the_default_schema_is_the_librarys_tables(tmp_path: Path) -> None:
    with open_session(tmp_path) as store:
        assert tables(store.session) == LIBRARY_TABLES | {"alembic_version"}


def test_applies_every_revision_once_and_keeps_rows_across_reopens(tmp_path: Path) -> None:
    with open_reader(tmp_path) as store:
        session = store.session
        assert tables(session) == LIBRARY_TABLES | {"alembic_version", "articles", "channels"}
        assert session.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        with write(session):
            insert(session, "C1")
    before = snapshot(tmp_path)

    with open_reader(tmp_path) as store:
        assert store.session.scalars(CHANNEL_IDS).all() == ["C1"]
    assert snapshot(tmp_path) == before


def test_a_host_adopts_the_stores_it_wrote_before_it_had_revisions(tmp_path: Path) -> None:
    first, unversioned = tmp_path / "first", tmp_path / "unversioned"
    for folder in (first, unversioned):
        folder.mkdir()
    build(first, *FIRST_VERSION, FIRST_CHANNEL)
    build(unversioned, "CREATE TABLE items (id INTEGER PRIMARY KEY)")

    with open_reader(first) as store:
        assert store.session.scalars(CHANNEL_IDS).all() == ["C1"]
        assert "articles" in tables(store.session)
    with open_reader(unversioned) as store:
        assert store.session.scalars(CHANNEL_IDS).all() == []
        assert "items" not in tables(store.session)


BROKEN_REVISION = """
from alembic import op
revision, down_revision = "reader_0004", "reader_0003"
branch_labels = depends_on = None
def upgrade():
    op.execute("CREATE TABLE half_done (id INTEGER)")
    op.execute("CREATE TABLE broken (")
"""


def test_a_failed_revision_leaves_the_store_as_it_was(tmp_path: Path) -> None:
    folder = tmp_path / "migrations"
    _ = shutil.copytree(READER.migrations, folder)
    _ = (folder / "versions" / "reader_0004.py").write_text(BROKEN_REVISION)
    build(tmp_path, *FIRST_VERSION, FIRST_CHANNEL)
    before = snapshot(tmp_path)
    broken = Schema(folder, "reader_0004", legacy_version=LEGACY_VERSION)

    with (
        pytest.raises(OperationalError, match="incomplete input"),
        open_session(tmp_path, schema=broken),
    ):
        pass

    assert snapshot(tmp_path) == before


def test_what_runs_before_an_upgrade_can_stop_it(tmp_path: Path) -> None:
    build(tmp_path, *FIRST_VERSION)
    before = snapshot(tmp_path)

    def refuse() -> None:
        raise StoreUnavailable("the backup before the upgrade failed")

    with (
        migration_connection(str(tmp_path / DB_FILE)) as connection,
        pytest.raises(StoreUnavailable, match="backup before the upgrade"),
    ):
        adopt(connection, READER, before_upgrade=refuse)
    assert snapshot(tmp_path) == before


def test_opening_refuses_a_missing_data_dir_or_a_broken_store_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mistyped = tmp_path / "dat"
    assert run(lambda: open_and_close(mistyped)) == 1
    assert capsys.readouterr().err == (
        f"Error: no data dir at {mistyped}. Create it, or correct the path.\n"
    )
    assert not mistyped.exists()

    _ = (tmp_path / DB_FILE).write_bytes(b"not a database, just some bytes " * 8)
    assert run(lambda: open_and_close(tmp_path)) == 1
    error = capsys.readouterr().err
    assert error.startswith("Error: the store file is not a SQLite database.")
    assert "SQLITE_NOTADB" in error


def test_an_error_the_sqlite3_module_raises_itself_keeps_its_traceback(tmp_path: Path) -> None:
    def unbindable_parameter() -> int:
        with open_session(tmp_path) as store:
            _ = store.session.execute(text("SELECT :value"), {"value": {"not": "bindable"}})
        return 0

    with pytest.raises(ProgrammingError, match="binding") as error:
        _ = run(unbindable_parameter)
    assert isinstance(error.value.orig, sqlite3.ProgrammingError)


@pytest.mark.parametrize(
    ("statements", "schema", "reason"),
    [
        (
            [*FIRST_VERSION, "ALTER TABLE channels ADD COLUMN note TEXT"],
            READER,
            "table channels",
        ),
        (["CREATE TABLE recipes (id INTEGER)"], BASELINE, "holds table recipes"),
        ([*FIRST_VERSION], BASELINE, "at schema version 1"),
        (["PRAGMA user_version = 3"], READER, "at schema version 3"),
        (
            [
                "CREATE TABLE alembic_version (version_num TEXT)",
                "INSERT INTO alembic_version VALUES ('reader_0002')",
            ],
            BASELINE,
            "Alembic revision reader_0002",
        ),
        (
            [
                "CREATE TABLE alembic_version (version_num TEXT)",
                "INSERT INTO alembic_version VALUES ('reader_0004')",
            ],
            READER,
            "Alembic revision reader_0004",
        ),
    ],
    ids=[
        "changed-table",
        "other-app",
        "host-legacy",
        "newer-legacy",
        "host-revision",
        "newer-revision",
    ],
)
def test_opening_refuses_a_store_another_or_a_newer_program_wrote_and_leaves_it_untouched(
    tmp_path: Path,
    *,
    statements: list[str],
    schema: Schema,
    reason: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The library alone must never change a store some other program owns: not its rows, and not
    its journal mode, which SQLite keeps in the file's own bytes."""
    build(tmp_path, *statements)
    path = tmp_path / DB_FILE
    before = path.read_bytes()

    assert run(lambda: open_and_close(tmp_path, schema)) == 1

    error = capsys.readouterr().err
    assert reason in error
    assert error.count("\n") == 1
    assert path.read_bytes() == before
    with pytest.raises(StoreUnavailable, match=reason):
        adopt_file(path, schema)
    assert path.read_bytes() == before


def test_a_restored_copy_is_adopted_only_when_it_is_whole(tmp_path: Path) -> None:
    """Litestream leaves its own table in every copy it restores, which is no damage."""
    with open_reader(tmp_path) as store, write(store.session):
        insert(store.session, "C1")
        _ = store.session.execute(text("CREATE TABLE _litestream_seq (id INTEGER, seq INTEGER)"))
    whole, damaged, empty = (tmp_path / f"{name}.sqlite3" for name in ("whole", "damaged", "empty"))
    copy_committed(tmp_path / DB_FILE, whole)
    adopt_file(whole, READER)
    with closing(sqlite3.connect(whole)) as raw:
        assert raw.execute("SELECT channel_id FROM channels").fetchall() == [("C1",)]

    copy_committed(tmp_path / DB_FILE, damaged)
    with closing(sqlite3.connect(damaged, autocommit=True)) as raw:
        _ = raw.execute("DROP TABLE token_counts")
    with pytest.raises(StoreUnavailable, match="table token_counts"):
        adopt_file(damaged, READER)
    with pytest.raises(StoreUnavailable, match="an empty database"):
        adopt_file(empty, READER)


def test_sets_the_pragmas_on_the_pinned_connection_and_cascades_deletes(tmp_path: Path) -> None:
    with open_session(tmp_path) as store:
        session = store.session
        pragmas = [
            session.execute(text(f"PRAGMA {name}")).scalar()
            for name in ("journal_mode", "busy_timeout", "foreign_keys")
        ]
        assert pragmas == ["wal", 5000, 1]

        with write(session):
            _ = session.execute(text("CREATE TEMP TABLE parents (id INTEGER PRIMARY KEY)"))
            _ = session.execute(
                text("CREATE TEMP TABLE children (parent REFERENCES parents ON DELETE CASCADE)")
            )
            _ = session.execute(text("INSERT INTO parents VALUES (1)"))
            _ = session.execute(text("INSERT INTO children VALUES (1)"))
            _ = session.execute(text("DELETE FROM parents"))
            assert session.execute(text("SELECT COUNT(*) FROM children")).scalar() == 0
