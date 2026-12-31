"""Upgrade a store through the revision that rebuilds `records`, in three transactions, on a copy.

SQLite drops a table with foreign keys on as though it deleted every row first, which runs a host's
`ON DELETE CASCADE` and empties the tables that point at `records`, or fails on a link with no
cascade. Its pragma cannot change inside a transaction, so no single transaction can rebuild
`records` and keep every other revision's cascades. The revisions before the rebuild therefore
commit together, the rebuild alone with foreign keys off, checking them all before it commits, and
the revisions after it together. Which revision rebuilds, the store says: the one after which
`records` has a `workspace` column.

Three commits would leave the store half upgraded if a later part failed, or if the program died
between two. So they run on a copy, and the upgraded copy goes into the store in one
write transaction, which SQLite's journal either finishes or undoes, a crash included. Until then
the store is as it was. So that no other connection writes the store after it was copied, the
upgrade needs the store to itself: it takes the file out of WAL, which SQLite refuses while another
connection has it open, and holds it in SQLite's exclusive locking mode, which WAL would not honour
once other connections had shared its memory. The file goes back to WAL when the upgrade ends.

The copy is SQLite's private temporary database. It spills to a file SQLite makes for its owner
alone and deletes as it opens it, so a large store need not fit in memory, no other program can
open the copy, and nothing of it is left by name when the upgrade ends, a crash included.
"""

import sqlite3
from collections.abc import Callable, Generator
from contextlib import contextmanager
from functools import partial

from pydantic import TypeAdapter
from sqlalchemy import URL, Connection, create_engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import ConnectionPoolEntry

from lazar_library.library_tables import refuse_dangling_rows
from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import Schema


def record_columns(connection: Connection) -> frozenset[str]:
    """The columns of `records`, none when the store has no such table yet."""
    names = connection.exec_driver_sql("SELECT name FROM pragma_table_info('records')").scalars()
    return frozenset(_NAMES.validate_python(list(names)))


def set_pragmas(connection: sqlite3.Connection) -> None:
    """Settings of the connection alone, which leave the file as it is."""
    _ = connection.execute("PRAGMA busy_timeout = 5000")
    _ = connection.execute("PRAGMA foreign_keys = ON")


@contextmanager
def migration_connection(database: str | None) -> Generator[Connection]:
    """One connection with driver autocommit and no write guard, so `BEGIN IMMEDIATE` is the only
    transaction. `database` is a path, empty for a private in-memory store, or None for SQLite's
    private temporary database.

    It never sets WAL: that rewrites the file's header, and this connection is the one that finds
    out whether the file is another program's."""
    if database is None:
        # SQLAlchemy reads an empty file name as `:memory:`; only sqlite3 given "" opens the
        # temporary database, which can spill to disk.
        engine = create_engine("sqlite+pysqlite://", creator=partial(sqlite3.connect, ""))
    else:
        engine = create_engine(URL.create("sqlite+pysqlite", database=database))

    def connect(dbapi_connection: DBAPIConnection, _record: ConnectionPoolEntry) -> None:
        if not isinstance(dbapi_connection, sqlite3.Connection):
            raise TypeError(f"expected a sqlite3 connection, got {type(dbapi_connection)}")
        dbapi_connection.isolation_level = None
        set_pragmas(dbapi_connection)

    event.listen(engine, "connect", connect)
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def upgrade_on_copy(
    connection: Connection,
    *,
    driver: sqlite3.Connection,
    schema: Schema,
    behind: Callable[[], str | None],
    check: Callable[[Connection], None],
) -> None:
    """Bring the store on a migration `connection`, whose sqlite3 connection is `driver`, to the
    head on a copy (`upgrade_by_revision`), then put the copy in its place, or leave it as it was.

    `behind` runs under the write lock before anything is copied. It returns the store's revision,
    `base` for one with none yet, or None when another opener already upgraded it. `check` runs on
    the copy after the last revision, inside a transaction, and what it raises leaves the store as
    it was."""
    with _held(connection):
        _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            current = behind()
            if current is None:
                connection.rollback()
                return
            connection.commit()
            # Taken only now, so `behind` could still let another connection read the store. In
            # exclusive locking mode SQLite keeps the lock past the commit, so no other connection
            # reads or writes the store until `_held` lets it go, and nothing is written to take it.
            _ = connection.exec_driver_sql("BEGIN EXCLUSIVE")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        with migration_connection(None) as copy:
            copied = sqlite_driver(copy)
            # Out of any transaction: a connection inside its own cannot read itself into a backup.
            driver.backup(copied)
            upgrade_by_revision(copy, schema=schema, current=current)
            _ = copy.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                check(copy)
                copy.commit()
            except BaseException:
                copy.rollback()
                raise
            copied.backup(driver)


def upgrade_by_revision(connection: Connection, *, schema: Schema, current: str) -> None:
    """Run the revisions after `current` up to the head in one transaction, as an ordinary upgrade
    does, unless one of them rebuilds `records`. Then they run again in three: those before it,
    the rebuild with foreign keys off, and those after it. Run with them on, the rebuild either
    failed or emptied a host's tables by cascade, and all is rolled back either way. A failure of
    any other revision stays its own."""
    from lazar_library.migrations.runner import upgrade

    revisions = _revisions(schema, current=current)
    _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
    for at, revision in enumerate(revisions):
        lacked = "workspace" not in record_columns(connection)
        try:
            upgrade(connection, schema.migrations, revision=revision)
        except BaseException as error:
            connection.rollback()
            if not lacked:
                raise
            _split(connection, schema=schema, revisions=revisions, at=at, failure=error)
            return
        if lacked and "workspace" in record_columns(connection):
            connection.rollback()
            _split(connection, schema=schema, revisions=revisions, at=at, failure=None)
            return
    connection.commit()


def _split(
    connection: Connection,
    *,
    schema: Schema,
    revisions: list[str],
    at: int,
    failure: BaseException | None,
) -> None:
    _in_one(connection, schema=schema, revisions=revisions[:at])
    _rebuild(connection, schema=schema, revision=revisions[at], failure=failure)
    _in_one(connection, schema=schema, revisions=revisions[at + 1 :])


def _in_one(connection: Connection, *, schema: Schema, revisions: list[str]) -> None:
    from lazar_library.migrations.runner import upgrade

    if not revisions:
        return
    _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        upgrade(connection, schema.migrations, revision=revisions[-1])
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _rebuild(
    connection: Connection, *, schema: Schema, revision: str, failure: BaseException | None
) -> None:
    from lazar_library.migrations.runner import upgrade

    _ = connection.exec_driver_sql("PRAGMA foreign_keys = OFF")
    try:
        _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            upgrade(connection, schema.migrations, revision=revision)
            rebuilt = "workspace" in record_columns(connection)
            if rebuilt:
                refuse_dangling_rows(connection)
        except BaseException:
            connection.rollback()
            raise
        if failure is not None and not rebuilt:
            # The revision does not rebuild `records`, so the failure with foreign keys on was its
            # own, and the run without them proves nothing.
            connection.rollback()
            raise failure
        connection.commit()
    finally:
        _ = connection.exec_driver_sql("PRAGMA foreign_keys = ON")


def _revisions(schema: Schema, *, current: str) -> list[str]:
    """The revisions after `current` up to the head, oldest first."""
    from alembic.script import ScriptDirectory

    from lazar_library.migrations.runner import alembic_config

    folder = ScriptDirectory.from_config(alembic_config(schema.migrations))
    newest_first = folder.iterate_revisions(schema.head, current)
    return [script.revision for script in reversed(list(newest_first))]


@contextmanager
def _held(connection: Connection) -> Generator[None]:
    """The store to this connection alone until the upgrade ends. Leaving exclusive mode takes
    effect at the connection's next read, which releases the lock."""
    [journal] = _JOURNAL.validate_python(connection.exec_driver_sql("PRAGMA journal_mode").one())
    if journal == "wal":
        try:
            _ = connection.exec_driver_sql("PRAGMA journal_mode = DELETE").one()
        except DBAPIError as error:
            raise StoreUnavailable(
                "this upgrade needs the store to itself, and another program has it open. Close "
                + "that program and open the store again"
            ) from error
    _ = connection.exec_driver_sql("PRAGMA locking_mode = EXCLUSIVE").one()
    try:
        yield
    finally:
        _ = connection.exec_driver_sql("PRAGMA locking_mode = NORMAL").one()
        _ = connection.exec_driver_sql("SELECT count(*) FROM sqlite_master").one()
        if journal == "wal":
            _ = connection.exec_driver_sql("PRAGMA journal_mode = WAL").one()


_NAMES = TypeAdapter(list[str])

_JOURNAL = TypeAdapter(tuple[str])


def sqlite_driver(connection: Connection) -> sqlite3.Connection:
    """The sqlite3 connection under a SQLAlchemy one."""
    driver = connection.connection.dbapi_connection
    if not isinstance(driver, sqlite3.Connection):
        raise TypeError(f"expected a sqlite3 connection, got {type(driver)}")
    return driver
