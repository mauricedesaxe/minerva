"""A host's own schema across the workspaces rebuild: its foreign keys, cascades, views, triggers and
indexes of `records` work after the upgrade as before it."""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from lazar_library.store import DB_FILE, adopt_file, open_session
from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import Schema
from tests.host import LEGACY_VERSION, READER

SHELVES = """
from alembic import op
revision, down_revision = "reader_0004", "reader_0003"
branch_labels = depends_on = None
def upgrade():
    op.execute("CREATE TABLE shelves (id INTEGER PRIMARY KEY)")
    op.execute(
        "CREATE TABLE books (id INTEGER PRIMARY KEY, "
        + "shelf_id INTEGER REFERENCES shelves (id) ON DELETE CASCADE)"
    )
    op.execute("INSERT INTO shelves VALUES (1)")
    op.execute("INSERT INTO books VALUES (1, 1)")
    op.execute("DELETE FROM shelves WHERE id = 1")
"""
"""A host revision after the rebuild whose cascade empties `books`."""

STRAY_TAG = """
from alembic import op
revision, down_revision = "reader_0004", "reader_0003"
branch_labels = depends_on = None
def upgrade():
    op.execute("INSERT INTO record_tags (record_id, tag) SELECT id + 999, 'stray' FROM records")
"""
"""A host revision after the rebuild that leaves a tag pointing at no record for each record: none
in the empty store the upgraded schema is checked against."""

DIES = """
import os
from alembic import op
revision, down_revision = "reader_0004", "reader_0003"
branch_labels = depends_on = None
def upgrade():
    op.execute("CREATE TABLE shelves (id INTEGER PRIMARY KEY)")
    bind = op.get_bind()
    [(held,)] = bind.exec_driver_sql("SELECT count(*) FROM records").all()
    if held and os.environ.get("DIE_IN_REVISION"):
        _ = bind.exec_driver_sql("PRAGMA cache_size = 1")
        _ = bind.exec_driver_sql(
            "CREATE TABLE ballast AS WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 "
            + "FROM n WHERE i < 5000) SELECT randomblob(1000) AS bytes FROM n"
        )
        temporary = os.environ["SQLITE_TMPDIR"]
        for fd in os.listdir("/proc/self/fd") if os.path.isdir("/proc/self/fd") else []:
            try:
                if os.readlink(f"/proc/self/fd/{fd}").startswith(temporary):
                    print(oct(os.stat(f"/proc/self/fd/{fd}").st_mode & 0o777), flush=True)
            except FileNotFoundError:
                pass
        os._exit(3)
"""
"""A host revision after the rebuild during which the program dies, as on a crash or a kill, when
it upgrades a store holding records: not the empty store the upgraded schema is checked against.
First it fills the copy past SQLite's page cache, so the copy spills to disk, and prints the access
mode of each file the program has open in SQLite's temporary folder, where `/proc` shows them."""

DEFERRED = """
from alembic import op
revision, down_revision = "reader_0004", "reader_0003"
branch_labels = depends_on = None
def upgrade():
    op.execute("CREATE TABLE shelves (id INTEGER PRIMARY KEY)")
    op.execute(
        "CREATE TABLE books (shelf_id INTEGER "
        + "REFERENCES shelves (id) DEFERRABLE INITIALLY DEFERRED)"
    )
    op.execute("INSERT INTO books VALUES (1)")
    op.execute("INSERT INTO shelves VALUES (1)")
"""
"""A host revision after the rebuild that is sound only as one transaction: its book points at a
shelf it makes afterwards, which a deferred foreign key checks at the commit."""

LINKED = (
    "CREATE TABLE shelves (id INTEGER PRIMARY KEY)",
    "CREATE TABLE books (shelf_id INTEGER REFERENCES shelves (id) DEFERRABLE INITIALLY DEFERRED)",
    "INSERT INTO books VALUES (1)",
)
"""What a host's first revision leaves for its second to finish: a book pointing at a shelf not
made yet, which a deferred foreign key checks only at the commit."""

PINS = (
    "CREATE TABLE pins (record_id INTEGER NOT NULL REFERENCES records (id))",
    "INSERT INTO pins VALUES (1)",
)
"""What a host revision before the rebuild adds after it wrote a record: a row pointing at it with
no cascade, which a drop of `records` with foreign keys on refuses."""

STRAY = "INSERT INTO record_tags (record_id, tag) VALUES (999, 'stray')"
"""A tag pointing at no record, written by a program with foreign keys off."""

ATTACHED = (
    'CREATE VIEW "record ""titles""" AS SELECT title FROM records',
    "CREATE INDEX records_by_title ON records (title)",
    "CREATE TABLE title_log (title TEXT)",
    '''CREATE TRIGGER "log ""titles""" AFTER INSERT ON records BEGIN
    INSERT INTO title_log VALUES (new.title); END''',
)
"""What a host made of `records` before the rebuild: a view, an index and a trigger, two of them
under names SQLite takes only in quotes."""

RECORD = """INSERT INTO records (id, collection, "key", title, text, data, own, content_sha,
version, created_at, updated_at) VALUES (1, 'note', 'idea:mint', 'Mint tea', '', '{}', 1, 'sha', 1,
'2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')"""


def _migrations(
    tmp_path: Path,
    *,
    newest: str | None = None,
    first: tuple[str, ...] = (),
    second: tuple[str, ...] = (),
) -> Path:
    """The reader host's migrations, with `newest` as a fourth revision, and `first` and `second`
    run at the end of its first and second."""
    folder = tmp_path / "migrations"
    _ = shutil.copytree(READER.migrations, folder)
    if newest is not None:
        _ = (folder / "versions" / "reader_0004.py").write_text(newest)
    for name, statements in (("reader_0001", first), ("reader_0002", second)):
        revision = folder / "versions" / f"{name}.py"
        lines = "".join(f"    op.execute({statement!r})\n" for statement in statements)
        _ = revision.write_text(revision.read_text() + lines)
    return folder


def _at(data_dir: Path, schema: Schema) -> None:
    with open_session(data_dir, schema=schema):
        pass


def _reader(folder: Path) -> dict[str, Schema]:
    """The reader host's schema at each of its heads, from a changed copy of its migrations."""
    heads = sorted(path.stem for path in (folder / "versions").glob("reader_*.py"))
    return {
        head: Schema(folder, head, legacy_version=LEGACY_VERSION, unversioned=READER.unversioned)
        for head in heads
    }


def _sql(data_dir: Path, *statements: str, keys: str = "ON") -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(data_dir / DB_FILE, isolation_level=None)) as connection:
        _ = connection.execute(f"PRAGMA foreign_keys = {keys}")
        found: list[tuple[object, ...]] = []
        for statement in statements:
            found = connection.execute(statement).fetchall()
        return found


def _contents(data_dir: Path) -> list[str]:
    """Every table, row and index of the store as SQL."""
    with closing(sqlite3.connect(data_dir / DB_FILE)) as connection:
        return list(connection.iterdump())


def _upgrade(data_dir: Path, schema: Schema, *, path: str) -> None:
    if path == "open":
        _at(data_dir, schema)
    else:
        adopt_file(data_dir / DB_FILE, schema)


@pytest.mark.parametrize("start", ["reader_0002", "reader_0003"])
def test_a_host_revision_after_the_rebuild_keeps_its_cascade(tmp_path: Path, start: str) -> None:
    """Foreign keys go off only for the revision that rebuilds `records`, even when one upgrade runs
    it and a later host revision together."""
    heads = _reader(_migrations(tmp_path, newest=SHELVES))
    _at(tmp_path, heads[start])
    _at(tmp_path, heads["reader_0004"])
    assert _sql(tmp_path, "SELECT * FROM books") == []
    assert _sql(tmp_path, "SELECT version_num FROM alembic_version") == [("reader_0004",)]
    assert _sql(tmp_path, "PRAGMA journal_mode") == [("wal",)]
    _ = _contents(tmp_path)


@pytest.mark.parametrize("path", ["open", "restore"])
def test_a_revision_failing_after_the_rebuild_committed_puts_the_store_back(
    tmp_path: Path, path: str
) -> None:
    """The rebuild commits apart from later revisions, on a copy, so a later one failing leaves the
    store as it was: no rebuilt `records`, and no revision past the one it had."""
    heads = _reader(_migrations(tmp_path, newest=STRAY_TAG))
    _at(tmp_path, heads["reader_0002"])
    _ = _sql(tmp_path, RECORD)
    before = _contents(tmp_path)
    with pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"):
        _upgrade(tmp_path, heads["reader_0004"], path=path)
    assert _contents(tmp_path) == before
    assert _sql(tmp_path, "SELECT version_num FROM alembic_version") == [("reader_0002",)]


@pytest.mark.parametrize("path", ["open", "restore"])
def test_a_rebuild_that_would_leave_a_dangling_row_changes_nothing(
    tmp_path: Path, path: str
) -> None:
    """Foreign keys are off for the rebuild, so it checks them all before it commits, rows written
    before the upgrade included."""
    heads = _reader(_migrations(tmp_path))
    _at(tmp_path, heads["reader_0002"])
    _ = _sql(tmp_path, RECORD, STRAY, keys="OFF")
    before = _contents(tmp_path)
    with pytest.raises(StoreUnavailable, match="record_tags that points at no row of records"):
        _upgrade(tmp_path, heads["reader_0003"], path=path)
    assert _contents(tmp_path) == before


def test_a_program_dying_after_the_rebuild_committed_leaves_the_store_as_it_was(
    tmp_path: Path,
) -> None:
    """The rebuild commits apart from later revisions, on a copy, so a program that dies after the
    rebuild committed there, before the last revision, leaves the store as it was, and the next
    open upgrades it. The copy was in SQLite's temporary database, so no file of it is left, and
    where `/proc` shows open files, its owner alone could read it while it lived, even where the
    program let everyone read what it made."""
    folder = _migrations(tmp_path, newest=DIES)
    heads = _reader(folder)
    _at(tmp_path, heads["reader_0002"])
    _ = _sql(tmp_path, RECORD)
    before = _contents(tmp_path)
    beside = sorted(tmp_path.iterdir())
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    opens = f"""
import os
_ = os.umask(0)
from pathlib import Path
from lazar_library.store import open_session
from lazar_library.store_schema import Schema
from tests.host import LEGACY_VERSION, READER
schema = Schema(
    Path({str(folder)!r}), "reader_0004", legacy_version=LEGACY_VERSION,
    unversioned=READER.unversioned,
)
with open_session(Path({str(tmp_path)!r}), schema=schema):
    pass
"""
    dying = {**os.environ, "DIE_IN_REVISION": "1", "SQLITE_TMPDIR": str(temporary)}
    died = subprocess.run(  # noqa: S603  # This interpreter, with the test's own script.
        [sys.executable, "-c", opens], env=dying, check=False, capture_output=True, text=True
    )
    modes = ["0o600"] if Path("/proc/self/fd").is_dir() else []
    assert (died.returncode, died.stdout.split()) == (3, modes)
    assert (sorted(tmp_path.iterdir()), list(temporary.iterdir())) == ([*beside, temporary], [])
    with closing(sqlite3.connect(tmp_path / DB_FILE)) as connection:
        assert list(connection.iterdump()) == before
    _at(tmp_path, heads["reader_0004"])
    assert _sql(tmp_path, "SELECT version_num FROM alembic_version") == [("reader_0004",)]
    assert _sql(tmp_path, "SELECT workspace, title FROM records") == [("shared", "Mint tea")]
    _ = _contents(tmp_path)


def test_an_upgrade_leaves_every_file_beside_the_store_as_it_was(tmp_path: Path) -> None:
    """Another store beside this one, even one named as an upgrade copy might be, is not this
    store's and stays through an upgrade and an open of the upgraded store."""
    heads = _reader(_migrations(tmp_path))
    _at(tmp_path, heads["reader_0002"])
    _ = _sql(tmp_path, RECORD)
    beside = [tmp_path / f".{DB_FILE}.upgrade.sqlite3", tmp_path / f"{DB_FILE}.bak"]
    for other in beside:
        with closing(sqlite3.connect(other)) as connection:
            _ = connection.execute("CREATE TABLE kept (note TEXT)")
            _ = connection.execute("INSERT INTO kept VALUES ('mine')")
            connection.commit()
    kept = [other.read_bytes() for other in beside]
    _at(tmp_path, heads["reader_0003"])
    _at(tmp_path, heads["reader_0003"])
    assert [other.read_bytes() for other in beside] == kept
    assert _sql(tmp_path, "SELECT workspace, title FROM records") == [("shared", "Mint tea")]


@pytest.mark.parametrize("head", ["reader_0002", "reader_0003"])
def test_a_link_one_host_revision_leaves_for_the_next_holds_in_a_new_store(
    tmp_path: Path, head: str
) -> None:
    """Revisions that do not rebuild `records` run in one transaction, as without workspaces, so a
    deferred link one leaves for the next to finish holds, whether or not the rebuild follows."""
    heads = _reader(_migrations(tmp_path, first=LINKED, second=("INSERT INTO shelves VALUES (1)",)))
    _at(tmp_path, heads[head])
    assert _sql(tmp_path, "SELECT * FROM books") == [(1,)]


def test_a_host_revision_after_the_rebuild_runs_as_one_transaction(tmp_path: Path) -> None:
    heads = _reader(_migrations(tmp_path, newest=DEFERRED))
    _at(tmp_path, heads["reader_0002"])
    _at(tmp_path, heads["reader_0004"])
    assert _sql(tmp_path, "SELECT * FROM books") == [(1,)]


@pytest.mark.parametrize("start", ["fresh", "existing"])
def test_records_a_host_revision_points_at_before_the_rebuild_outlast_it(
    tmp_path: Path, start: str
) -> None:
    """A row pointing at a record with no cascade outlasts the rebuild in a new store as in one
    that was at the revision before, the empty store the schema is checked against included."""
    heads = _reader(_migrations(tmp_path, second=(RECORD, *PINS)))
    if start == "existing":
        _at(tmp_path, heads["reader_0002"])
    _at(tmp_path, heads["reader_0003"])
    assert _sql(tmp_path, "SELECT * FROM pins") == [(1,)]
    assert _sql(tmp_path, "SELECT workspace, title FROM records") == [("shared", "Mint tea")]


def test_an_upgrade_through_the_rebuild_waits_for_the_store_to_itself(tmp_path: Path) -> None:
    """Between two revisions no other program may read or write the store, so one that has it open
    stops the upgrade before anything changes."""
    heads = _reader(_migrations(tmp_path))
    _at(tmp_path, heads["reader_0002"])
    before = _contents(tmp_path)
    with closing(sqlite3.connect(tmp_path / DB_FILE)) as other:
        _ = other.execute("SELECT count(*) FROM records").fetchall()
        with pytest.raises(StoreUnavailable, match="another program has it open"):
            _at(tmp_path, heads["reader_0003"])
    assert _contents(tmp_path) == before


def test_a_hosts_view_trigger_and_index_of_records_outlast_the_rebuild(tmp_path: Path) -> None:
    heads = _reader(_migrations(tmp_path, second=ATTACHED))
    _at(tmp_path, heads["reader_0002"])
    _ = _sql(tmp_path, RECORD)
    _at(tmp_path, heads["reader_0003"])
    assert _sql(tmp_path, 'SELECT title FROM "record ""titles"""') == [("Mint tea",)]
    assert _sql(tmp_path, "SELECT * FROM title_log") == [("Mint tea",)]
    later = RECORD.replace("(id, ", "(workspace, id, ").replace(
        "(1, 'note', 'idea:mint', 'Mint tea'", "('shared', 2, 'note', 'b', 'Tea'"
    )
    _ = _sql(tmp_path, later)
    assert _sql(tmp_path, "SELECT * FROM title_log") == [("Mint tea",), ("Tea",)]
    indexes = "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'records'"
    assert ("records_by_title",) in _sql(tmp_path, indexes)
