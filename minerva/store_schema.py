"""What schema a store has, and whether this code can account for it."""

import hashlib
import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from sqlalchemy import URL, Connection, create_engine

from minerva.store_errors import StoreUnavailable


@dataclass(frozen=True)
class Schema:
    """The Alembic revisions a host's stores follow. The first one must create the library's tables
    with `library_tables.LIBRARY_TABLES`, or hold the same definitions, and one of them must run
    `library_tables.CALLERS` and a later one `library_tables.WORKSPACES`."""

    migrations: Path
    """The folder with `env.py` and `versions/`."""
    head: str
    """The newest revision. It is stated rather than read from the folder, so opening an up-to-date
    store never loads Alembic."""
    legacy_version: int = 0
    """The last `PRAGMA user_version` a host's stores reached before Alembic owned the schema. Its
    first revision has to upgrade every store at or below it, and leaves the number in place."""
    unversioned: tuple[tuple[tuple[str, str], ...], ...] = ()
    """The (type, name) list of each non-empty schema the first revision can adopt from a store
    that holds no version at all."""


BASELINE = Schema(Path(__file__).resolve().parent / "baseline", "library_0003")
"""The library's tables alone. Its revision name is one no host is likely to use, so a host's own
store is refused, not mistaken for an up-to-date one."""


class SchemaObject(NamedTuple):
    """One row of `sqlite_master`: a table, index, view or trigger and the DDL SQLite stored."""

    type: str
    name: str
    tbl_name: str
    sql: str | None


UNFINGERPRINTED = "alembic_version"
"""Alembic's own table. Adoption adds it, so it never counts as a schema difference."""

D1_MIGRATIONS_TABLE = "d1_migrations"
"""Wrangler's D1 migration bookkeeping table. Created when `wrangler d1 migrations apply` runs."""

REPLICATOR_PREFIX = "_litestream_"
"""Litestream creates `_litestream_seq` and `_litestream_lock` in the store it replicates, and in
every copy restored from it. They are its bookkeeping, not the host's schema."""

WORD_INDEX_PREFIX = "_word_"
"""D1 stores derived FTS5 word-index tables (`_word_notes`, `_word_fts`, `_word_places` and FTS5
shadow tables) beside the canonical tables. They are rebuilt from `records`, not part of the
store's schema."""

_DERIVED_PREFIXES = (REPLICATOR_PREFIX, WORD_INDEX_PREFIX)


class VersionState(NamedTuple):
    """What the store says about its schema: Alembic's revisions, if the table exists, and the
    `user_version` number."""

    revisions: tuple[str, ...] | None
    user_version: int

    def is_at_head(self, schema: Schema) -> bool:
        """Raises for a store this schema cannot account for. False for one its revisions know how
        to upgrade."""
        if self.revisions is not None:
            if self.revisions == (schema.head,):
                return True
            if len(self.revisions) == 1 and _known(schema, self.revisions[0]):
                return False
            raise StoreUnavailable(_unknown(self._revision_text(), f"revision {schema.head}"))
        if self.user_version > schema.legacy_version:
            state = f"schema version {self.user_version}"
            raise StoreUnavailable(_unknown(state, f"version {schema.legacy_version}"))
        return False

    def describe(self) -> str:
        if self.revisions is None:
            return f"schema version {self.user_version}"
        return self._revision_text()

    def _revision_text(self) -> str:
        if self.revisions is None or len(self.revisions) == 1:
            return f"Alembic revision {self.revisions[0] if self.revisions else 'none'}"
        return f"{len(self.revisions)} Alembic revisions ({', '.join(self.revisions)})"


def _known(schema: Schema, revision: str) -> bool:
    from minerva.migrations.runner import known_revisions

    return revision in known_revisions(schema.migrations)


def _unknown(state: str, known: str) -> str:
    return (
        f"the store is at {state}, but this program's schema ends at {known}. It was written by a "
        + "newer or a different program. Open it with that one"
    )


def owned_schema(objects: list[SchemaObject]) -> list[SchemaObject]:
    return sorted((o for o in objects if _owned(o)), key=lambda o: (o.type, o.name))


def _owned(item: SchemaObject) -> bool:
    """Litestream and derived word-index objects are matched on their table (and `_word_` on object
    name too), so indexes, triggers and FTS5 shadow tables on those tables are left out."""
    if item.name.startswith("sqlite_") or item.name in (UNFINGERPRINTED, D1_MIGRATIONS_TABLE):
        return False
    if item.name.startswith(WORD_INDEX_PREFIX):
        return False
    return not item.tbl_name.startswith(_DERIVED_PREFIXES)


def fingerprint(objects: list[SchemaObject]) -> str:
    return hashlib.sha256(json.dumps([list(o) for o in objects]).encode()).hexdigest()


def first_difference(actual: list[SchemaObject], expected: list[SchemaObject]) -> str | None:
    """Name the first object, by type and name, that one schema lacks or stores differently."""
    by_key = {(o.type, o.name): o for o in actual}
    wanted = {(o.type, o.name): o for o in expected}
    for key in sorted(by_key.keys() | wanted.keys()):
        if by_key.get(key) != wanted.get(key):
            kind, name = key
            return f"{kind} {name}"
    return None


@contextmanager
def file_connection(path: Path) -> Generator[Connection]:
    """A short-lived AUTOCOMMIT connection to a SQLite file outside the normal store session, such
    as a copy or a downloaded restore. It sets no pragmas, so it leaves the file's journal mode and
    bytes as they were, and it has no write guard and runs no migration."""
    engine = create_engine(
        URL.create("sqlite+pysqlite", database=str(path)), isolation_level="AUTOCOMMIT"
    )
    try:
        with engine.connect() as connection:
            yield connection
    finally:
        engine.dispose()


def refuse_unknown_unversioned(schema: Schema, objects: list[SchemaObject]) -> None:
    """No revision knows what a store without a version holds, beyond the shapes the host names."""
    if not objects or tuple((o.type, o.name) for o in objects) in schema.unversioned:
        return
    unknown = ", ".join(f"{o.type} {o.name}" for o in objects)
    message = (
        f"the store has no schema version but holds {unknown}. This program did not write it, so "
        + "choose another file or restore the store from a backup"
    )
    raise StoreUnavailable(message)
