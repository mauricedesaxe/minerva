"""The workspaces plan: a store from version 0.4.0 keeps every row when it takes workspaces, and
every record lands in the workspace `shared`."""

import itertools
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from returns.result import Success
from sqlalchemy import MetaData, Table, create_engine, insert, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from lazar_library.gemini import GeminiClient
from lazar_library.index import index_records
from lazar_library.store import DB_FILE, open_session
from lazar_library.store_records import RecordInput, delete, put
from lazar_library.store_schema import BASELINE, Schema
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini, FakeService
from tests.host import SEARCHABLE

BEFORE = Schema(BASELINE.migrations, "library_0002")
HISTORIES = ("saved", "edited", "deleted", "indexed")
"""What can have happened to one note before the upgrade."""

STORED_RECORDS = (
    'CREATE TABLE "records" (\n'
    "\tid INTEGER NOT NULL, \n"
    "\tworkspace TEXT NOT NULL, \n"
    "\tcollection TEXT NOT NULL, \n"
    '\t"key" TEXT NOT NULL, \n'
    "\ttitle TEXT NOT NULL, \n"
    "\ttext TEXT NOT NULL, \n"
    "\tdata TEXT NOT NULL, \n"
    "\turl TEXT, \n"
    "\tauthor TEXT, \n"
    "\toccurred_at TEXT, \n"
    "\town INTEGER NOT NULL, \n"
    "\tcontent_sha TEXT NOT NULL, \n"
    "\tversion INTEGER NOT NULL, \n"
    "\tindexed_version INTEGER DEFAULT '0' NOT NULL, \n"
    "\tindexed_workspace TEXT, \n"
    "\tcreated_at TEXT NOT NULL, \n"
    "\tupdated_at TEXT NOT NULL, \n"
    "\tdeleted_at TEXT, \n"
    "\tsaved_by TEXT, \n"
    "\tPRIMARY KEY (id), \n"
    '\tUNIQUE (workspace, collection, "key")\n'
    ")"
)
"""What SQLite keeps after `ALTER TABLE records_new RENAME TO records`: it quotes the new name."""

Rows = dict[str, list[dict[str, object]]]


REMINDER = RecordInput(
    collection="reminder", key="0", title="", text="", data={"status": "pending"}, tags=("tea",)
)


def _build(session: Session, histories: tuple[str, ...]) -> None:
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    target = SearchIndex(FakeService().index, client, dims=4)
    for number, history in enumerate(histories, start=1):
        _ = put(
            session,
            REMINDER.model_copy(update={"key": str(number), "text": "Follow it."}),
            request_key=f"{number}-put",
        ).unwrap()
        if history == "edited":
            changed = REMINDER.model_copy(update={"key": str(number), "text": "Follow it twice."})
            _ = put(session, changed, request_key=f"{number}-edit").unwrap()
        if history == "deleted":
            _ = delete(session, "reminder", key=str(number), request_key=f"{number}-gone").unwrap()
        if history == "indexed":
            done = index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal(1))
            assert isinstance(done, Success)


def _rows(data_dir: Path) -> Rows:
    engine = create_engine(f"sqlite:///{data_dir / DB_FILE}", poolclass=NullPool)
    names = _tables(data_dir)
    with engine.connect() as connection:
        return {
            name: sorted(
                (
                    dict(row)
                    for row in connection.execute(
                        select(Table(name, MetaData(), autoload_with=engine, resolve_fks=False))
                    ).mappings()
                ),
                key=repr,
            )
            for name in names
        }


def _tables(data_dir: Path) -> list[str]:
    with closing(sqlite3.connect(data_dir / DB_FILE)) as raw:
        found = raw.execute(
            """SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
            AND name != 'alembic_version' ORDER BY name"""
        ).fetchall()
    return [str(name) for (name,) in found]


def _as_0_4_0(new: Rows, old_dir: Path) -> None:
    """The rows written now, put into the tables version 0.4.0 kept them in. A table it did not
    have yet holds nothing in these stores."""
    with open_session(old_dir, schema=BEFORE):
        pass
    kept_then = set(_tables(old_dir))
    engine = create_engine(f"sqlite:///{old_dir / DB_FILE}", poolclass=NullPool)
    with engine.begin() as connection:
        for name, rows in new.items():
            if name not in kept_then:
                assert rows == [], name
                continue
            table = Table(name, MetaData(), autoload_with=engine, resolve_fks=False)
            for row in rows:
                kept = {column.name: row[column.name] for column in table.columns}
                _ = connection.execute(insert(table).values(kept))


def test_every_row_survives_the_upgrade_and_lands_in_shared(tmp_path: Path) -> None:
    """Rule R3: the upgrade keeps every record, id, version, tag, receipt and chunk, and every
    record's workspace becomes `shared`, waiting to be sent to that workspace's namespace. Checked
    for every store of up to three notes, each saved, edited, deleted or indexed."""
    checked = 0
    for size in range(4):
        for histories in itertools.combinations_with_replacement(HISTORIES, size):
            case = tmp_path / str(checked)
            new, old = case / "new", case / "old"
            new.mkdir(parents=True)
            old.mkdir()
            with open_session(new) as store:
                _build(store.session, histories)
            written = _rows(new)
            _as_0_4_0(written, old)
            with open_session(old):
                pass
            expected = written | {
                "records": sorted(
                    (
                        row
                        | {"workspace": "shared", "indexed_version": 0, "indexed_workspace": None}
                        for row in written["records"]
                    ),
                    key=repr,
                )
            }
            assert _rows(old) == expected, histories
            checked += 1
    assert checked == 35


def test_the_upgraded_table_reads_as_sqlite_keeps_it(tmp_path: Path) -> None:
    with open_session(tmp_path, schema=BEFORE):
        pass
    with open_session(tmp_path):
        pass
    with closing(sqlite3.connect(tmp_path / DB_FILE)) as raw:
        [(stored,)] = raw.execute("SELECT sql FROM sqlite_master WHERE name = 'records'").fetchall()
        assert raw.execute("PRAGMA foreign_key_check").fetchall() == []
        indexes = raw.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'records'"
        ).fetchall()
    assert stored == STORED_RECORDS
    assert indexes == [("sqlite_autoindex_records_1",)]
