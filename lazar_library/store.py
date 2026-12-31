"""Open a local SQLite store and bring its schema up to date.

A command opens one engine, pins one connection, and binds one Session to it. Reads run in
physical autocommit. Writes run inside `write(session)` units that take the lock with
`BEGIN IMMEDIATE`. A guard below the SQL text refuses any write outside a unit.

Alembic owns the schema. `open_session` brings a store to the current head on a separate
migration connection before the command's engine connects, and refuses a store whose schema it
cannot account for.
"""

import sqlite3
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from pydantic import TypeAdapter
from sqlalchemy import URL, Connection, Engine, create_engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection, ExceptionContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import ConnectionPoolEntry

from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import (
    BASELINE,
    Schema,
    SchemaObject,
    VersionState,
    file_connection,
    fingerprint,
    first_difference,
    owned_schema,
    refuse_unknown_unversioned,
)

DB_FILE = "library.sqlite3"

_VERSION_ROW = TypeAdapter(tuple[int])

WRITE_OUTSIDE_UNIT = "write outside a write unit"
"""The guard's message. It names a bug in the calling code, never a store the user has to fix."""


@dataclass(frozen=True)
class Store:
    """One command's view of the store: a Session bound to one pinned connection."""

    session: Session


@contextmanager
def open_session(
    data_dir: Path,
    *,
    schema: Schema = BASELINE,
    db_file: str = DB_FILE,
    after_write: Callable[[Path], None] | None = None,
) -> Generator[Store]:
    """Open the store in an existing data dir, migrated, on one pinned connection.

    The dir is never created, so a mistyped path fails instead of reading an empty new store as
    though it were the real one. The upgrade runs first on its own connection, closed before the
    engine connects, so it never counts as a write.

    `after_write` runs on exit when a committed unit changed rows, after the Session closed, so a
    failed command's Session state can never hide its own error. A rolled-back unit never counts.
    A host can use it to check that its backups still follow the store.
    """
    if not data_dir.is_dir():
        raise StoreUnavailable(f"no data dir at {data_dir}. Create it, or correct the path")
    path = data_dir / db_file
    with migration_connection(str(path)) as migrator:
        adopt(migrator, schema)
    engine = _engine(path)
    try:
        with engine.connect() as connection:
            session = Session(bind=connection, expire_on_commit=False)
            try:
                yield Store(session)
            finally:
                changed = _changed(connection)
                session.close()
                if changed and after_write is not None:
                    after_write(data_dir)
    finally:
        engine.dispose()


def _changed(connection: Connection) -> bool:
    """An invalidated connection has nothing to count."""
    return not connection.invalidated and _units(connection).committed > 0


@contextmanager
def write(session: Session) -> Generator[None]:
    """One write unit on the Session's pinned connection: `BEGIN IMMEDIATE`, then commit.

    A nested unit joins the outer one, so a repository function can wrap itself and a caller can
    still group several calls. It is not a savepoint: an exception that escapes the outer unit
    rolls the whole unit back, and one the outer body swallows leaves the inner rows in it.

    The unit starts by committing the logical transaction, which flushes pending ORM objects
    outside a unit and so trips the guard. Add objects inside the unit.

    `BEGIN IMMEDIATE` goes through `session.connection()`, so the Session owns the Connection's
    transaction. Sent to the bare Connection first, the Session would join it as external and
    `session.commit()` would leave it open."""
    connection = _pinned(session)
    units = _units(connection)
    if units.depth > 0:
        units.depth += 1
        try:
            yield
        finally:
            units.depth -= 1
        return
    session.commit()
    driver = _driver(connection)
    started_at = driver.total_changes
    units.depth = 1
    try:
        _ = session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        units.depth = 0
    units.committed += driver.total_changes - started_at


@contextmanager
def one_moment(session: Session) -> Generator[None]:
    """Every read inside sees the store as it stands at the first one, whatever others save
    meanwhile. Inside a write unit that already holds, and what is pending is written first.

    It begins on the driver, below the guard, which still refuses every write."""
    driver = _driver(_pinned(session))
    if driver.in_transaction:
        session.flush()
        yield
        return
    _ = driver.execute("BEGIN")
    try:
        yield
    finally:
        driver.rollback()


@dataclass
class _Units:
    """Write unit bookkeeping on one pinned connection, born with its DBAPI connection.

    `committed` sums the `total_changes` delta of every committed unit, and decides whether
    `after_write` runs. `guarding` is true while a statement runs outside every unit, and the authorizer
    reads it."""

    depth: int = 0
    committed: int = 0
    guarding: bool = False


_UNITS = "lazar_library_units"


def _engine(path: Path) -> Engine:
    """One engine per command, with the pragmas, the write guard, and a refusal to reconnect.

    The pool hands out one connection, and a reconnect after invalidation would swap the DBAPI
    connection under the unit counters. The second connect raises instead.

    The guard is a SQLite authorizer, consulted when a statement is prepared. The driver's
    statement cache would replay a write prepared inside a unit without preparing it again, so
    the cache is off. That costs one prepare per statement, about a microsecond."""
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)), connect_args={"cached_statements": 0}
    )
    connected = False

    def connect(dbapi_connection: DBAPIConnection, record: ConnectionPoolEntry) -> None:
        nonlocal connected
        if connected:
            raise RuntimeError("the store connection was invalidated. Reopen the store")
        connected = True
        if not isinstance(dbapi_connection, sqlite3.Connection):
            raise TypeError(f"expected a sqlite3 connection, got {type(dbapi_connection)}")
        dbapi_connection.isolation_level = None
        _set_pragmas(dbapi_connection)
        _ = dbapi_connection.execute("PRAGMA journal_mode = WAL")
        units = _Units()
        record.info[_UNITS] = units
        dbapi_connection.set_authorizer(_authorizer(units))

    event.listen(engine, "connect", connect)
    event.listen(engine, "before_cursor_execute", _guard_on)
    event.listen(engine, "after_cursor_execute", _guard_off)
    event.listen(engine, "handle_error", _guard_error)
    return engine


def _set_pragmas(connection: sqlite3.Connection) -> None:
    """Settings of the connection alone, which leave the file as it is."""
    _ = connection.execute("PRAGMA busy_timeout = 5000")
    _ = connection.execute("PRAGMA foreign_keys = ON")


_READ_ACTIONS = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
"""What a guarded statement may do, besides a read `PRAGMA`. Every other action writes, or starts
a transaction outside `write()`."""

_PRAGMAS_READING_A_TABLE = frozenset(
    {"table_info", "table_xinfo", "index_list", "index_info", "index_xinfo", "foreign_key_list"}
)
"""The pragmas whose argument names what to describe, so reflection passes the guard. Any other
`PRAGMA name = value` or `PRAGMA name(value)` sets something, `user_version` included."""


def _authorizer(
    units: _Units,
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    """Refuse every write below the SQL text while a guarded statement is being prepared: DML
    behind a comment or a CTE, `REPLACE`, an `executemany`, DDL. SQLite consults it at prepare
    time only, so the driver's statement cache is off (see `_engine`).

    Unlike `PRAGMA query_only`, it changes no connection state, so a read still being stepped
    (a `UNION ALL` whose later arm has not opened yet, an outer result iterated while another
    statement runs) is never expired by it."""

    def authorize(action: int, *names: str | None) -> int:
        # SQLite passes four names after the action: two that depend on it, then the database
        # and the trigger or view.
        if not units.guarding or action in _READ_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_PRAGMA and _reads(names[0], names[1]):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _reads(pragma: str | None, argument: str | None) -> bool:
    return argument is None or pragma in _PRAGMAS_READING_A_TABLE


def _guard_on(connection: Connection, *_cursor_args: object) -> None:
    """Guard a statement outside every unit. Set, not only raised, so a flag a failed statement
    left behind can never deny a write inside the next unit."""
    units = _units(connection)
    units.guarding = units.depth == 0


def _guard_off(connection: Connection, *_cursor_args: object) -> None:
    _units(connection).guarding = False


def _guard_error(context: ExceptionContext) -> BaseException | None:
    """Turn the authorizer's refusal into the guard's bug, and let the reconnect refusal through
    unwrapped. Both are bugs in the calling code, so neither gets a `DBAPIError` coat."""
    connection = context.connection
    original = context.original_exception
    if connection is None or connection.invalidated:
        return original if isinstance(original, RuntimeError) else None
    units = _units(connection)
    guarded = units.guarding
    units.guarding = False
    if guarded and error_name(original) == "SQLITE_AUTH":
        return RuntimeError(WRITE_OUTSIDE_UNIT)
    return None


def _pinned(session: Session) -> Connection:
    bind = session.bind
    if not isinstance(bind, Connection):
        raise TypeError(f"expected a Session bound to one Connection, got {type(bind)}")
    return bind


def _units(connection: Connection) -> _Units:
    units: object = connection.info[_UNITS]
    if not isinstance(units, _Units):
        raise TypeError(f"expected the connection's unit bookkeeping, got {type(units)}")
    return units


def _driver(connection: Connection) -> sqlite3.Connection:
    driver = connection.connection.dbapi_connection
    if not isinstance(driver, sqlite3.Connection):
        raise TypeError(f"expected a sqlite3 connection, got {type(driver)}")
    return driver


@contextmanager
def migration_connection(database: str) -> Generator[Connection]:
    """One connection with driver autocommit and no write guard, so `BEGIN IMMEDIATE` is the only
    transaction. `database` is a path, or empty for a private in-memory store.

    It never sets WAL: that rewrites the file's header, and this connection is the one that finds
    out whether the file is another program's."""
    engine = create_engine(URL.create("sqlite+pysqlite", database=database))

    def connect(dbapi_connection: DBAPIConnection, _record: ConnectionPoolEntry) -> None:
        if not isinstance(dbapi_connection, sqlite3.Connection):
            raise TypeError(f"expected a sqlite3 connection, got {type(dbapi_connection)}")
        dbapi_connection.isolation_level = None
        _set_pragmas(dbapi_connection)

    event.listen(engine, "connect", connect)
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


_SCHEMA_ROWS = TypeAdapter(list[SchemaObject])


def copy_committed(path: Path, target: Path) -> None:
    """Copy the store's last committed state, which a writer holding the lock does not block."""
    with file_connection(path) as source, file_connection(target) as copy:
        try:
            _driver(source).backup(_driver(copy))
        except sqlite3.Error as error:
            raise StoreUnavailable(f"copying the store failed ({error})") from error


def adopt(
    connection: Connection, schema: Schema, *, before_upgrade: Callable[[], None] | None = None
) -> None:
    """Bring the store on a `migration_connection` to the schema's head, or refuse it.

    An up-to-date store takes no write lock. Otherwise the state is read again under the lock, so
    a concurrent opener cannot upgrade twice. The upgraded schema must hash like a fresh store at
    the head before it commits, because a revision edited after it shipped leaves older stores with
    DDL the current text never produces. `before_upgrade` runs under the lock, so a copy it makes
    misses no write, and what it raises stops the upgrade."""
    if version_state(connection, schema).is_at_head(schema):
        return
    from lazar_library.migrations.runner import upgrade

    _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        if version_state(connection, schema).is_at_head(schema):
            connection.rollback()
            return
        if before_upgrade is not None:
            before_upgrade()
        upgrade(connection, schema.migrations, revision=schema.head)
        _check_fingerprint(connection, schema)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def adopt_file(path: Path, schema: Schema) -> None:
    """Bring a SQLite file that is not the live store, such as a downloaded restore, to the head
    on a migration connection, or raise `StoreUnavailable` naming why.

    Stricter than opening the store: an empty file is refused, an Alembic store must still hold the
    schema's `legacy_version`, and a file already at the head has its schema fingerprinted."""
    with migration_connection(str(path)) as connection:
        _refuse_unrestorable(connection, schema)
        adopt(connection, schema)
        _check_fingerprint(connection, schema)


def _refuse_unrestorable(connection: Connection, schema: Schema) -> None:
    state = version_state(connection, schema)
    _ = state.is_at_head(schema)  # Raises for a version state this schema cannot account for.
    if state.revisions is None:
        if state.user_version == 0 and not schema_objects(connection):
            raise StoreUnavailable("an empty database, not a store")
        return
    if state.user_version != schema.legacy_version:
        message = (
            f"the store is at Alembic revision {state.revisions[0]} with schema version "
            + f"{state.user_version}, but every Alembic store keeps schema version "
            + str(schema.legacy_version)
        )
        raise StoreUnavailable(message)


def _check_fingerprint(connection: Connection, schema: Schema) -> None:
    expected = _fresh_schema(schema)
    actual = schema_objects(connection)
    if fingerprint(actual) == fingerprint(expected):
        return
    message = (
        f"the store's schema differs from what revision {schema.head} produces, at "
        + f"{first_difference(actual, expected)}. Restore it from a backup, or open it with the "
        + "program that wrote it"
    )
    raise StoreUnavailable(message)


_REVISION_ROWS = TypeAdapter(list[str])


def version_state(connection: Connection, schema: Schema) -> VersionState:
    [user_version] = _VERSION_ROW.validate_python(
        tuple(connection.exec_driver_sql("PRAGMA user_version").one())
    )
    rows = connection.exec_driver_sql(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'alembic_version'"
    )
    if rows.first() is None:
        if user_version == 0:
            refuse_unknown_unversioned(schema, schema_objects(connection))
        return VersionState(None, user_version)
    revisions = connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalars()
    return VersionState(tuple(_REVISION_ROWS.validate_python(list(revisions))), user_version)


@cache
def _fresh_schema(schema: Schema) -> list[SchemaObject]:
    """The schema an empty in-memory store has at the head. Cached, so a process compares many
    stores against one upgrade."""
    from lazar_library.migrations.runner import upgrade

    with migration_connection("") as connection:
        _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
        upgrade(connection, schema.migrations, revision=schema.head)
        connection.commit()
        return schema_objects(connection)


def schema_objects(connection: Connection) -> list[SchemaObject]:
    """The schema the host owns, ordered by type and name. SQLite's internal objects, Alembic's
    version table and Litestream's tables are left out."""
    rows = connection.exec_driver_sql("SELECT type, name, tbl_name, sql FROM sqlite_master")
    objects = _SCHEMA_ROWS.validate_python([tuple(row) for row in rows])
    return owned_schema(objects)


STORE_FAILURES: dict[str, str] = {
    "SQLITE_BUSY": "another process holds the store's write lock. Retry when it finishes",
    "SQLITE_LOCKED": "another connection holds a lock on the store. Retry when it finishes",
    "SQLITE_NOTADB": "the store file is not a SQLite database. Restore it from a backup",
    "SQLITE_CORRUPT": "the store file is corrupt. Restore it from a backup",
    "SQLITE_FULL": "the disk is full",
    "SQLITE_READONLY": "the store is read-only",
    "SQLITE_CANTOPEN": "the store file cannot be opened",
    "SQLITE_IOERR": "the disk failed to read or write the store",
}
"""Store failures the user fixes outside the program, keyed by SQLite's primary result code name.
Any other SQLite error is a bug and keeps its traceback."""


def run(main: Callable[[], int]) -> int:
    """Run a CLI's `main`, turning a store failure into one error line and exit 1.

    This is each CLI's process edge, so it is the one place that catches these. A failure raised
    through the Session arrives wrapped in `DBAPIError`."""
    try:
        return main()
    except StoreUnavailable as error:
        _ = sys.stderr.write(f"Error: {error}.\n")
        return 1
    except DBAPIError as error:
        meaning = store_failure(error)
        if meaning is None:
            raise
        _ = sys.stderr.write(f"Error: {meaning} ({error_name(error.orig)}: {error.orig}).\n")
        return 1


def store_failure(error: DBAPIError) -> str | None:
    """What a store failure means to the user, or None when the error is a bug."""
    code = primary_code(error.orig)
    return None if code is None else STORE_FAILURES.get(code)


def primary_code(error: BaseException | None) -> str | None:
    """SQLite reports extended codes such as `SQLITE_BUSY_SNAPSHOT`. The primary one is the first
    two parts."""
    name = error_name(error)
    return None if name is None else "_".join(name.split("_")[:2])


def error_name(error: BaseException | None) -> str | None:
    """Errors the `sqlite3` module raises itself, such as a wrong bind count, carry no name."""
    name: object = getattr(error, "sqlite_errorname", None)
    return name if isinstance(name, str) else None


def write_unit_open(session: Session) -> bool:
    """Whether the Session's pinned connection owns a write unit. A provider fake asserts this is
    false on every call, which proves no unit spans a network call."""
    return _units(_pinned(session)).depth > 0
