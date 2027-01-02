"""An app that keeps its own tables beside the library's: a reader of channels and articles."""

import sqlite3
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import NamedTuple

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from lazar_library.collections import NOTE, Collection
from lazar_library.library import Library
from lazar_library.store import DB_FILE, open_session
from lazar_library.store_schema import Schema
from minerva.sources import SOURCE

LEGACY_VERSION = 2
READER = Schema(
    Path(__file__).parent / "host_migrations",
    "reader_0003",
    legacy_version=LEGACY_VERSION,
    unversioned=((("table", "items"),),),
)


class ReminderRecord(BaseModel):
    status: str


REMINDER = Collection("reminder", r"^[a-z0-9-]+$", "Something to look at again", ReminderRecord)
LIBRARY = Library(extra=(REMINDER,))
SEARCHABLE = LIBRARY.catalog.searchable
CATALOG = LIBRARY.catalog
assert {NOTE, SOURCE, "reminder"} == SEARCHABLE


open_reader = partial(open_session, schema=READER)


FIRST_CHANNEL = "INSERT INTO channels VALUES ('C1', 'Harbor News', '2026-10-17')"
"""A write on a raw connection beside the store."""
CHANNEL_INSERT = text("INSERT INTO channels VALUES (:id, 'Harbor News', '2026-10-17')")
"""A write through the Session."""


def insert(session: Session, channel_id: str) -> None:
    _ = session.execute(CHANNEL_INSERT, {"id": channel_id})


CHANNEL_IDS = text("SELECT channel_id FROM channels ORDER BY 1")


def driver_connection(session: Session) -> sqlite3.Connection:
    driver: object = session.connection().connection.dbapi_connection
    assert isinstance(driver, sqlite3.Connection)
    return driver


class Snapshot(NamedTuple):
    version: int
    dump: tuple[str, ...]


def snapshot(data_dir: Path) -> Snapshot:
    """Everything a store's file says: its version, its definitions and its rows."""
    with closing(sqlite3.connect(data_dir / DB_FILE)) as raw:
        [version] = raw.execute("PRAGMA user_version").fetchone()
        return Snapshot(version, tuple(raw.iterdump()))


def build(data_dir: Path, *statements: str) -> None:
    with closing(sqlite3.connect(data_dir / DB_FILE, autocommit=True)) as raw:
        for statement in statements:
            _ = raw.execute(statement)


FIRST_VERSION = (
    """
            CREATE TABLE channels (
                channel_id TEXT PRIMARY KEY, title TEXT NOT NULL, followed_at TEXT NOT NULL
            )
        """.strip(),
    "PRAGMA user_version = 1",
)
"""A store from the reader's first version, before it kept articles."""
