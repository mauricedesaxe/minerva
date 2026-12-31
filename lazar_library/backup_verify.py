"""Prove a restored copy before anything is moved: integrity, a version state the host wrote, an
upgrade to the head, and no dangling foreign keys."""

from pathlib import Path

from pydantic import TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy.exc import DatabaseError

from lazar_library.store import adopt_file
from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import Schema, file_connection

_INTEGRITY_ROWS = TypeAdapter(list[tuple[str]])
_DANGLING_ROWS = TypeAdapter(list[tuple[str, int | None, str, int]])
"""`PRAGMA foreign_key_check`: the child table, its rowid (NULL without one), the parent, and
the foreign key's id."""


def verified(restored: Path, *, origin: str, schema: Schema) -> Result[str, str]:
    """Prove the copy before anything is moved: integrity, a version state the host wrote, an
    upgrade to the head with the head's fingerprint, and no dangling foreign keys."""
    return (
        _check_integrity(restored)
        .bind(lambda _: _upgrade(restored, schema))
        .map(lambda _: origin)
        .alt(lambda why: f"refusing {origin}: {why}")
    )


def pragma(path: Path, statement: str) -> list[tuple[object, ...]]:
    """Run one PRAGMA against a store file and return its rows. The live store qualifies only once
    its agent has stopped."""
    with file_connection(path) as connection:
        return [tuple(row) for row in connection.exec_driver_sql(f"PRAGMA {statement}")]


def _check_integrity(restored: Path) -> Result[None, str]:
    try:
        rows = _INTEGRITY_ROWS.validate_python(pragma(restored, "integrity_check"))
    except DatabaseError as error:
        return Failure(f"not a SQLite database: {error.orig}")
    if rows != [("ok",)]:
        return Failure("integrity_check failed: " + "; ".join(row[0] for row in rows))
    return Success(None)


def _upgrade(restored: Path, schema: Schema) -> Result[None, str]:
    try:
        adopt_file(restored, schema)
        dangling = _DANGLING_ROWS.validate_python(pragma(restored, "foreign_key_check"))
    except StoreUnavailable as error:
        return Failure(str(error))
    except DatabaseError as error:
        return Failure(f"the upgrade to the head failed: {error.orig}")
    if dangling:
        first = dangling[0]
        return Failure(
            f"foreign_key_check found {len(dangling)} dangling rows, first {first[0]} rowid "
            + f"{first[1]} pointing at a missing {first[2]} row"
        )
    return Success(None)
