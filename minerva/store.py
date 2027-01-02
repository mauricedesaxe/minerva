"""Open a local SQLite store and bring its schema up to date.

A command opens one engine, pins one connection, and binds one Session to it. Reads run in
physical autocommit. Writes run inside `write(session)` units that take the lock with
`BEGIN IMMEDIATE`. A guard below the SQL text refuses any write outside a unit.

Alembic owns the schema. `open_session` brings a store to the current head on a separate
migration connection before the command's engine connects, and refuses a store whose schema it
cannot account for. `open_current_session` never creates or migrates one: it opens only a store
that is already at the head.
"""

import sqlite3
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import NamedTuple

from pydantic import TypeAdapter
from sqlalchemy import URL, Connection, Engine, create_engine, event
from sqlalchemy.engine.interfaces import DBAPIConnection, ExceptionContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlalchemy.pool import ConnectionPoolEntry

from minerva.store_errors import StoreUnavailable

# Importable from here too, where hosts found it before the guard had a module of its own.
from minerva.store_guard import WRITE_OUTSIDE_UNIT as WRITE_OUTSIDE_UNIT
from minerva.store_guard import arm, error_name, guard, units_of
from minerva.store_schema import (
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
from minerva.store_upgrade import (
    migration_connection,
    record_columns,
    set_pragmas,
    sqlite_driver,
    upgrade_by_revision,
    upgrade_on_copy,
)

DB_FILE = "library.sqlite3"

_VERSION_ROW = TypeAdapter(tuple[int])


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
    with _pinned_store(_engine(path), data_dir=data_dir, after_write=after_write) as store:
        yield store


@contextmanager
def open_current_session(
    data_dir: Path,
    *,
    schema: Schema,
    db_file: str = DB_FILE,
    after_write: Callable[[Path], None] | None = None,
) -> Generator[Store]:
    """Open the store in `data_dir` only if it is already at `schema.head`, for code that must
    never create or migrate a store, such as a host whose own command does its migrations.

    The file is opened with SQLite's `mode=rw`, which refuses a missing file rather than create
    it, so no check beforehand can race a store being removed. The revision is read on the
    connection the Session gets, so a store replaced meanwhile cannot be the one written to, and
    before WAL is turned on, so a refused store keeps its exact bytes. `after_write` runs as it
    does for `open_session`, and so says whether the session wrote."""
    path = data_dir / db_file
    with _pinned_store(
        _engine(path, existing=True),
        data_dir=data_dir,
        after_write=after_write,
        check=partial(_refuse_another, schema=schema),
    ) as store:
        yield store


@contextmanager
def _pinned_store(
    engine: Engine,
    *,
    data_dir: Path,
    after_write: Callable[[Path], None] | None,
    check: Callable[[Connection], None] | None = None,
) -> Generator[Store]:
    """`check` reads the pinned connection before WAL is on. What it raises closes the engine,
    so the connection never reaches a Session."""
    try:
        with engine.connect() as connection:
            if check is not None:
                check(connection)
                # The check's reads began a transaction on the Connection. A Session would join it
                # as external, and its commits would then never reach SQLite.
                connection.rollback()
            # Closed at once: an open cursor stays a statement in progress, which no commit passes.
            sqlite_driver(connection).execute("PRAGMA journal_mode = WAL").close()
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


def _refuse_another(connection: Connection, schema: Schema) -> None:
    state = version_state(connection, schema)
    if state.revisions != (schema.head,):
        raise StoreUnavailable(
            f"the store must already be at revision {schema.head}, and is at "
            + state.describe()
            + ". Migrate it with the program that owns it"
        )


def _changed(connection: Connection) -> bool:
    """An invalidated connection has nothing to count."""
    return not connection.invalidated and units_of(connection).committed > 0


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
    units = units_of(connection)
    if units.depth > 0:
        units.depth += 1
        try:
            yield
        finally:
            units.depth -= 1
        return
    session.commit()
    driver = sqlite_driver(connection)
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
    driver = sqlite_driver(_pinned(session))
    if driver.in_transaction:
        session.flush()
        yield
        return
    _ = driver.execute("BEGIN")
    try:
        yield
    finally:
        driver.rollback()


def _engine(path: Path, *, existing: bool = False) -> Engine:
    """One engine per command, with the pragmas, the write guard, and a refusal to reconnect.
    WAL is left to `_pinned_store`. `existing` opens the file with SQLite's `mode=rw`, which never
    creates it.

    The pool hands out one connection, and a reconnect after invalidation would swap the DBAPI
    connection under the unit counters. The second connect raises instead.

    The guard is a SQLite authorizer, consulted when a statement is prepared. The driver's
    statement cache would replay a write prepared inside a unit without preparing it again, so
    the cache is off. That costs one prepare per statement, about a microsecond."""
    # SQLAlchemy passes a URI through only when the URL's query names `uri`. Given in
    # `connect_args`, the URI would be read as a relative path.
    url = (
        URL.create(
            "sqlite+pysqlite",
            database=path.resolve().as_uri(),
            query={"mode": "rw", "uri": "true"},
        )
        if existing
        else URL.create("sqlite+pysqlite", database=str(path))
    )
    engine = create_engine(url, connect_args={"cached_statements": 0})
    connected = False

    def connect(dbapi_connection: DBAPIConnection, record: ConnectionPoolEntry) -> None:
        nonlocal connected
        if connected:
            raise RuntimeError("the store connection was invalidated. Reopen the store")
        connected = True
        if not isinstance(dbapi_connection, sqlite3.Connection):
            raise TypeError(f"expected a sqlite3 connection, got {type(dbapi_connection)}")
        dbapi_connection.isolation_level = None
        set_pragmas(dbapi_connection)
        arm(dbapi_connection, record)

    event.listen(engine, "connect", connect)
    guard(engine)
    if existing:
        event.listen(engine, "handle_error", partial(_missing_store, path))
    return engine


def _missing_store(path: Path, context: ExceptionContext) -> BaseException | None:
    """`mode=rw` refuses a missing file with the same SQLITE_CANTOPEN as an unreadable one."""
    if context.connection is not None or path.exists():
        return None
    if primary_code(context.original_exception) != "SQLITE_CANTOPEN":
        return None
    return StoreUnavailable(f"no store at {path}")


def _pinned(session: Session) -> Connection:
    bind = session.bind
    if not isinstance(bind, Connection):
        raise TypeError(f"expected a Session bound to one Connection, got {type(bind)}")
    return bind


_SCHEMA_ROWS = TypeAdapter(list[SchemaObject])


def copy_committed(path: Path, target: Path) -> None:
    """Copy the store's last committed state, which a writer holding the lock does not block."""
    with file_connection(path) as source, file_connection(target) as copy:
        try:
            sqlite_driver(source).backup(sqlite_driver(copy))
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
    misses no write, and what it raises stops the upgrade. An upgrade that still has to give
    `records` the workspace column the head has goes in three transactions on a copy instead
    (`store_upgrade`), a new store's included."""
    if version_state(connection, schema).is_at_head(schema):
        return
    if "workspace" in _fresh(schema).record_columns - record_columns(connection):
        upgrade_on_copy(
            connection,
            driver=sqlite_driver(connection),
            schema=schema,
            behind=partial(_behind, connection, schema=schema, before_upgrade=before_upgrade),
            check=partial(_check_fingerprint, schema=schema),
        )
        return
    from minerva.migrations.runner import upgrade

    _ = connection.exec_driver_sql("BEGIN IMMEDIATE")
    try:
        if _behind(connection, schema=schema, before_upgrade=before_upgrade) is None:
            connection.rollback()
            return
        upgrade(connection, schema.migrations, revision=schema.head)
        _check_fingerprint(connection, schema)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


def _behind(
    connection: Connection, *, schema: Schema, before_upgrade: Callable[[], None] | None
) -> str | None:
    """Under the write lock: the store's revision, `base` for one with none yet, or None when
    another opener already upgraded it. `before_upgrade` runs only when there is an upgrade to run."""
    state = version_state(connection, schema)
    if state.is_at_head(schema):
        return None
    if before_upgrade is not None:
        before_upgrade()
    return "base" if state.revisions is None else state.revisions[0]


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
    expected = _fresh(schema).objects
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


class Fresh(NamedTuple):
    """What an empty store has at the head: its schema, and the columns of its `records`."""

    objects: list[SchemaObject]
    record_columns: frozenset[str]


@cache
def _fresh(schema: Schema) -> Fresh:
    """An empty in-memory store brought to the head as an upgrade runs, in one transaction or, for
    the `records` rebuild, three, so revisions that fill `records` before it work here too. Cached,
    so a process compares many stores against one upgrade."""
    with migration_connection("") as connection:
        upgrade_by_revision(connection, schema=schema, current="base")
        return Fresh(schema_objects(connection), record_columns(connection))


def schema_objects(connection: Connection) -> list[SchemaObject]:
    """The schema the host owns, ordered by type and name. SQLite's internal objects, Alembic's
    version table, Litestream's tables (`_litestream_*`) and derived word-index objects (`_word_*`)
    are left out."""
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


def write_unit_open(session: Session) -> bool:
    """Whether the Session's pinned connection owns a write unit. A provider fake asserts this is
    false on every call, which proves no unit spans a network call."""
    return units_of(_pinned(session)).depth > 0
