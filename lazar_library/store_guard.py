"""The write guard: a store connection refuses every write outside a `store.write` unit, below the
SQL text, and keeps the bookkeeping of the units it runs.

This module imports nothing from the package, so `store` can arm its engines with it.
"""

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, event
from sqlalchemy.engine.interfaces import ExceptionContext
from sqlalchemy.pool import ConnectionPoolEntry

WRITE_OUTSIDE_UNIT = "write outside a write unit"
"""The guard's message. It names a bug in the calling code, never a store the user has to fix."""


@dataclass
class Units:
    """Write unit bookkeeping on one pinned connection, born with its DBAPI connection.

    `committed` sums the `total_changes` delta of every committed unit, and decides whether
    `after_write` runs. `guarding` is true while a statement runs outside every unit, and the authorizer
    reads it."""

    depth: int = 0
    committed: int = 0
    guarding: bool = False


_UNITS = "lazar_library_units"


def arm(connection: sqlite3.Connection, record: ConnectionPoolEntry) -> None:
    """Give a newly connected store connection its unit bookkeeping and its authorizer."""
    units = Units()
    record.info[_UNITS] = units
    connection.set_authorizer(_authorizer(units))


def guard(engine: Engine) -> None:
    event.listen(engine, "before_cursor_execute", _guard_on)
    event.listen(engine, "after_cursor_execute", _guard_off)
    event.listen(engine, "handle_error", _guard_error)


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
    units: Units,
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    """Refuse every write below the SQL text while a guarded statement is being prepared: DML
    behind a comment or a CTE, `REPLACE`, an `executemany`, DDL. SQLite consults it at prepare
    time only, so the driver's statement cache is off (see `store._engine`).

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
    units = units_of(connection)
    units.guarding = units.depth == 0


def _guard_off(connection: Connection, *_cursor_args: object) -> None:
    units_of(connection).guarding = False


def _guard_error(context: ExceptionContext) -> BaseException | None:
    """Turn the authorizer's refusal into the guard's bug, and let the reconnect refusal through
    unwrapped. Both are bugs in the calling code, so neither gets a `DBAPIError` coat."""
    connection = context.connection
    original = context.original_exception
    if connection is None or connection.invalidated:
        return original if isinstance(original, RuntimeError) else None
    units = units_of(connection)
    guarded = units.guarding
    units.guarding = False
    if guarded and error_name(original) == "SQLITE_AUTH":
        return RuntimeError(WRITE_OUTSIDE_UNIT)
    return None


def units_of(connection: Connection) -> Units:
    units: object = connection.info[_UNITS]
    if not isinstance(units, Units):
        raise TypeError(f"expected the connection's unit bookkeeping, got {type(units)}")
    return units


def error_name(error: BaseException | None) -> str | None:
    """Errors the `sqlite3` module raises itself, such as a wrong bind count, carry no name."""
    name: object = getattr(error, "sqlite_errorname", None)
    return name if isinstance(name, str) else None
