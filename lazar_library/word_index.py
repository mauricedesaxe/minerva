"""The saved word index: which words each note holds, in a file of its own beside the store.

It is derived from the store and never a second home. A search brings it up to date before it reads
it, so a save does no work for it and it can always be deleted. The store's `requests` table is a
log, because every save and delete adds one receipt in its own transaction. So the index keeps the
last receipt it has read, and follows the ones after it.

It starts over from the notes whenever that log cannot tell what changed: the store was restored,
migrated or vacuumed, or the index is missing, damaged or of another layout. When its file cannot
be used at all, a search builds the same index in memory.
"""

import json
import os
import sqlite3
import stat
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import closing, contextmanager, suppress
from itertools import batched
from pathlib import Path
from typing import NamedTuple

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.index import record_document
from lazar_library.store import one_moment, primary_code, write_unit_open
from lazar_library.store_records_models import Record


class Layout(NamedTuple):
    """One kind of index file, beside the store."""

    suffix: str
    number: int
    """A file with another number is started over."""
    tables: tuple[str, ...]


WORDS = (
    "CREATE VIRTUAL TABLE words USING fts5("
    + "text, content='', tokenize='porter unicode61 remove_diacritics 2')",
    "CREATE VIRTUAL TABLE places USING fts5vocab('words', 'instance')",
)
"""A text is one `doc` in `words`, which keeps where each word stands and not the text. An edit adds
a doc and leaves the old one behind, because taking words out needs the old text, or a newer SQLite
than some Pythons carry. So a doc's number is never used again, even once its text is gone."""

LAYOUT = 2
"""Raise it when a table below, the tokenizer or the text a note is found by changes. 2 keeps each
note's workspace."""

_NOTES = Layout(
    ".words",
    LAYOUT,
    (
        "CREATE TABLE source "
        + "(schema_version, revisions, receipt, request_key, saved_at, collections)",
        "CREATE TABLE notes (id INTEGER PRIMARY KEY, doc INTEGER NOT NULL UNIQUE, "
        + "version INTEGER NOT NULL, workspace TEXT NOT NULL, collection TEXT NOT NULL, "
        + "key TEXT NOT NULL, "
        + "author TEXT NOT NULL, own INTEGER NOT NULL, day TEXT NOT NULL, length INTEGER NOT NULL)",
        *WORDS,
    ),
)

SPARE_DOCS = 1000
"""How many docs may be left behind, beyond one for each note, before the index starts over."""

LOCK_WAIT_SECONDS = 5.0
_BATCH = 500

_UNAVAILABLE = frozenset(
    {
        "SQLITE_BUSY",
        "SQLITE_LOCKED",
        "SQLITE_READONLY",
        "SQLITE_CANTOPEN",
        "SQLITE_FULL",
        "SQLITE_IOERR",
        "SQLITE_PERM",
    }
)
"""What says nothing against the file's content, so the file is left as it is."""

_DAMAGED = frozenset({"SQLITE_CORRUPT", "SQLITE_NOTADB"})
"""From a file that was just emptied, these blame the disk."""

_NUMBER = TypeAdapter(tuple[int])
_NUMBERS = TypeAdapter(list[tuple[int]])
_COUNTED = TypeAdapter(list[tuple[int, int]])
_TOKENS = TypeAdapter(list[tuple[int, str]])
_SIZES = TypeAdapter(list[tuple[int, bytes]])


class _Source(NamedTuple):
    """The state of the store that the index stands for."""

    schema_version: int
    """SQLite raises it on every schema change and on `VACUUM`, which may renumber receipts."""
    revisions: str
    """A migration may rewrite notes with no receipt."""
    receipt: int
    request_key: str
    saved_at: str
    """With the key, it tells this receipt from one that took its number after a restore, even
    when the same request was sent again."""


_SOURCE = TypeAdapter(tuple[_Source, frozenset[str]])


def ask_notes[T](
    session: Session, searchable: Iterable[str], *, ask: Callable[[sqlite3.Connection], T]
) -> T:
    """Run `ask` on an index that holds every note as the session sees it now.

    `ask` reads `notes`, `words` and `places`, and may read the store. Both stand still while it
    runs. It may run again when the file turns out to be damaged."""
    wanted = frozenset(searchable)
    with suppress(Unusable, OSError):
        return use_file(
            session, _NOTES, use=lambda index: _ask_file(index, session, wanted=wanted, ask=ask)
        )
    with words_in_memory(_NOTES) as index:
        _ = index.execute("BEGIN")
        with one_moment(session):
            _start_over(index, session, now=_standing(session), collections=wanted)
            return ask(index)


class Unusable(Exception):
    """The file cannot be used now, for a reason outside this program."""


def use_file[T](session: Session, layout: Layout, *, use: Callable[[sqlite3.Connection], T]) -> T:
    """Run `use` on the index file of this kind beside the session's store, laid out and in no
    transaction. It runs again, on an empty index, when the file turns out to be damaged. An
    `Unusable` or `OSError` leaves the caller to do without the file."""
    store = Path(str(session.connection().engine.url.database))
    path = store.with_name(store.name + layout.suffix)
    mode = store.stat().st_mode
    try:
        with _telling_unusable(_UNAVAILABLE), _file(path, layout, mode=mode) as index:
            return use(index)
    except sqlite3.DatabaseError:
        with _telling_unusable(_UNAVAILABLE | _DAMAGED):
            _empty(path)
            with _file(path, layout, mode=mode) as index:
                return use(index)


@contextmanager
def _telling_unusable(codes: frozenset[str]) -> Generator[None]:
    """Any other error passes, so a bug here fails a search instead of making each one slow."""
    try:
        yield
    except sqlite3.DatabaseError as error:
        if primary_code(error) in codes:
            raise Unusable from error
        raise


@contextmanager
def _file(path: Path, layout: Layout, *, mode: int) -> Generator[sqlite3.Connection]:
    _create(path, mode=mode)
    with _opened(str(path)) as index:
        # An answer left unread would hold a statement open, and no transaction could commit.
        _ = index.execute("PRAGMA journal_mode = WAL").fetchall()
        # A power cut may then take back the last commits, which the next search makes up for.
        _ = index.execute("PRAGMA synchronous = NORMAL")
        _lay_out(index, layout)
        yield index


def _ask_file[T](
    index: sqlite3.Connection,
    session: Session,
    *,
    wanted: frozenset[str],
    ask: Callable[[sqlite3.Connection], T],
) -> T:
    """Only a search that finds something to add takes the index's write lock.

    The index is always read before the store. The other way round, a search could wait for the
    lock with an old view of the store, and take a newer index for that of another store."""
    _ = index.execute("BEGIN")
    held = _held(index)
    with one_moment(session):
        if held is not None and _is_current(held, session, wanted=wanted):
            return ask(index)
    _ = index.execute("ROLLBACK")
    _ = index.execute("BEGIN IMMEDIATE")
    held = _held(index)
    with one_moment(session):
        _catch_up(index, session, held=held, wanted=wanted)
        answer = ask(index)
    # Inside a write unit the session sees saves that may still be rolled back.
    _ = index.execute("ROLLBACK" if write_unit_open(session) else "COMMIT")
    return answer


def _create(path: Path, *, mode: int) -> None:
    """The index says which words the texts hold, so no one may read it who cannot read the store,
    also after the store's own mode was changed."""
    with suppress(FileExistsError):
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    # The database comes first, because SQLite gives a new file beside it the database's mode.
    for ending in ("", "-wal", "-shm", "-journal"):
        with suppress(FileNotFoundError):
            _match_mode(path.with_name(path.name + ending), wanted=mode & 0o777)


def _match_mode(path: Path, *, wanted: int) -> None:
    now = path.stat().st_mode
    if not stat.S_ISREG(now) or now & 0o777 == wanted:
        return
    try:
        path.chmod(wanted)
    except PermissionError:
        # Only the owner may change it. A file that is too narrow gives nothing away.
        if now & 0o777 & ~wanted:
            raise


@contextmanager
def _opened(database: str) -> Generator[sqlite3.Connection]:
    with closing(
        sqlite3.connect(database, timeout=LOCK_WAIT_SECONDS, isolation_level=None)
    ) as index:
        yield index


@contextmanager
def words_in_memory(layout: Layout = _NOTES) -> Generator[sqlite3.Connection]:
    with _opened(":memory:") as index:
        _lay_out(index, layout)
        yield index


def _lay_out(index: sqlite3.Connection, layout: Layout) -> None:
    if _is_laid_out(index, layout):
        return
    _ = index.execute("BEGIN IMMEDIATE")
    if not _is_laid_out(index, layout):
        [objects] = _NUMBER.validate_python(
            index.execute("SELECT count(*) FROM sqlite_master").fetchone()
        )
        if objects:
            _ = index.execute("ROLLBACK")
            raise sqlite3.DatabaseError("the word index has another layout")
        for statement in layout.tables:
            _ = index.execute(statement)
        _ = index.execute(f"PRAGMA user_version = {layout.number}")
    _ = index.execute("COMMIT")


def _is_laid_out(index: sqlite3.Connection, layout: Layout) -> bool:
    [number] = _NUMBER.validate_python(index.execute("PRAGMA user_version").fetchone())
    return number == layout.number


def _empty(path: Path) -> None:
    """Make any file an empty database, in place. Deleting it instead could leave another process
    writing to a WAL that no longer belongs to the file at that path."""
    with _opened(str(path)) as index:
        _ = index.setconfig(sqlite3.SQLITE_DBCONFIG_RESET_DATABASE)
        _ = index.execute("VACUUM")


def _held(index: sqlite3.Connection) -> tuple[_Source, frozenset[str]] | None:
    row: tuple[object, ...] | None = index.execute("SELECT * FROM source").fetchone()
    return None if row is None else _SOURCE.validate_python((row[:-1], json.loads(str(row[-1]))))


_REVISIONS = "SELECT coalesce(group_concat(version_num), '') FROM alembic_version"
_RECEIPT = """
SELECT q.rowid, q.request_key, coalesce(
    (SELECT r.updated_at FROM records r
     WHERE r.id = q.record_id AND r.version = json_extract(q.outcome, '$.version')),
    (SELECT json_extract(v.snapshot, '$.updated_at') FROM record_versions v
     WHERE v.record_id = q.record_id AND v.version = json_extract(q.outcome, '$.version')),
    '')
FROM requests q
"""


def _standing(session: Session, *, receipt: int | None = None) -> _Source:
    """The store as it is now, at its last receipt or at the one asked for."""
    store = session.connection()
    [schema_version] = store.exec_driver_sql("PRAGMA schema_version").one()
    [revisions] = store.exec_driver_sql(_REVISIONS).one()
    row = (
        store.exec_driver_sql(f"{_RECEIPT} ORDER BY q.rowid DESC LIMIT 1")
        if receipt is None
        else store.exec_driver_sql(f"{_RECEIPT} WHERE q.rowid = ?", (receipt,))
    ).first()
    if row is None:
        return _Source(schema_version, revisions, receipt=0, request_key="", saved_at="")
    return _Source(schema_version, revisions, *row)


def _is_current(
    held: tuple[_Source, frozenset[str]], session: Session, *, wanted: frozenset[str]
) -> bool:
    """A store with no receipt has no log to follow, so its index is never taken for current."""
    source, collections = held
    return source.receipt > 0 and wanted <= collections and source == _standing(session)


def _catch_up(
    index: sqlite3.Connection,
    session: Session,
    *,
    held: tuple[_Source, frozenset[str]] | None,
    wanted: frozenset[str],
) -> None:
    now = _standing(session)
    collections = wanted if held is None else wanted | held[1]
    if (
        held is None
        or held[1] != collections
        or held[0].receipt == 0
        or held[0] != _standing(session, receipt=held[0].receipt)
        or not _follow(index, session, since=held[0].receipt, collections=collections)
    ):
        _start_over(index, session, now=now, collections=collections)
        return
    _write_source(index, now, collections=collections)


def _write_source(index: sqlite3.Connection, now: _Source, *, collections: frozenset[str]) -> None:
    _ = index.execute("DELETE FROM source")
    _ = index.execute(
        "INSERT INTO source VALUES (?, ?, ?, ?, ?, ?)", (*now, json.dumps(sorted(collections)))
    )


def _start_over(
    index: sqlite3.Connection, session: Session, *, now: _Source, collections: frozenset[str]
) -> None:
    """The collections only ever grow, so two programs that search different ones in the same store
    do not undo each other's work."""
    _ = index.execute("DELETE FROM notes")
    _ = index.execute("INSERT INTO words (words) VALUES ('delete-all')")
    live = (
        select(Record)
        .where(Record.collection.in_(collections), Record.deleted_at.is_(None))
        .execution_options(yield_per=_BATCH, populate_existing=True)
    )
    _add(index, session.scalars(live), after=0)
    _write_source(index, now, collections=collections)


def _follow(
    index: sqlite3.Connection, session: Session, *, since: int, collections: frozenset[str]
) -> bool:
    """Read again each note with a later receipt. False when too many docs are left behind."""
    changed = _NUMBERS.validate_python(
        [
            tuple(row)
            for row in session.connection().exec_driver_sql(
                "SELECT DISTINCT record_id FROM requests WHERE rowid > ?", (since,)
            )
        ]
    )
    last = last_doc(index)
    [kept] = _NUMBER.validate_python(index.execute("SELECT count(*) FROM notes").fetchone())
    if last + len(changed) > 2 * kept + SPARE_DOCS:
        return False
    _ = index.executemany("DELETE FROM notes WHERE id = ?", changed)
    for some in batched(changed, _BATCH):
        rows = session.scalars(
            select(Record)
            .where(
                Record.id.in_([number for (number,) in some]),
                Record.collection.in_(collections),
                Record.deleted_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
        last = _add(index, rows, after=last)
    return True


def last_doc(index: sqlite3.Connection) -> int:
    """The highest number any text has had, also one that is gone."""
    [last] = _NUMBER.validate_python(
        index.execute("SELECT coalesce(max(id), 0) FROM words_docsize").fetchone()
    )
    return last


def _add(index: sqlite3.Connection, rows: Iterable[Record], *, after: int) -> int:
    """The last doc used."""
    for some in batched(rows, _BATCH):
        documents = [(row, record_document(row)) for row in some]
        lengths = add_texts(index, [document.content for _, document in documents], after=after)
        _ = index.executemany(
            "INSERT INTO notes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    row.id,
                    doc,
                    row.version,
                    row.workspace,
                    row.collection,
                    row.key,
                    document.author.casefold().removeprefix("@"),
                    row.own,
                    document.published_at.date().isoformat(),
                    length,
                )
                for (row, document), (doc, length) in zip(documents, lengths.items(), strict=True)
            ),
        )
        after += len(some)
    return after


def add_texts(index: sqlite3.Connection, texts: Sequence[str], *, after: int) -> dict[int, int]:
    """Add each text as the next doc. Each doc's length, in words as SQLite counts them."""
    _ = index.executemany(
        "INSERT INTO words (rowid, text) VALUES (?, ?)", enumerate(texts, start=after + 1)
    )
    sizes = index.execute("SELECT id, sz FROM words_docsize WHERE id > ? ORDER BY id", (after,))
    return {doc: _varint(size) for doc, size in _SIZES.validate_python(sizes.fetchall())}


def _varint(data: bytes) -> int:
    """SQLite's variable-length integer, which FTS5 keeps a text's length as: seven bits to a byte,
    the highest first. No text reaches the ninth byte, which would hold eight."""
    value = 0
    for byte in data:
        value = value << 7 | byte & 0x7F
    return value


def tokens(texts: Sequence[str]) -> list[tuple[str, ...]]:
    """What the index calls each word of each text, such as `tea` for "Teas"."""
    with words_in_memory() as index:
        _ = add_texts(index, texts, after=0)
        found: list[list[str]] = [[] for _ in texts]
        rows = index.execute("SELECT doc, term FROM places ORDER BY doc, offset")
        for doc, term in _TOKENS.validate_python(rows.fetchall()):
            found[doc - 1].append(term)
        return [tuple(terms) for terms in found]


def occurrences(index: sqlite3.Connection, phrase: tuple[str, ...]) -> dict[int, int]:
    """How often each doc holds the phrase, its words side by side. `phrase` comes from `tokens`."""
    if len(phrase) == 1:
        rows = index.execute("SELECT doc, count(*) FROM places WHERE term = ? GROUP BY doc", phrase)
        return dict(_COUNTED.validate_python(rows.fetchall()))
    starts: set[tuple[int, int]] | None = None
    for step, term in enumerate(phrase):
        rows = index.execute("SELECT doc, offset - ? FROM places WHERE term = ?", (step, term))
        here = set(_COUNTED.validate_python(rows.fetchall()))
        starts = here if starts is None else starts & here
    counted: dict[int, int] = {}
    for doc, _ in starts or ():
        counted[doc] = counted.get(doc, 0) + 1
    return counted
