"""The plan for the saved word index: a search answers as a full reread of the notes would, after
any order of saves, deletes, searches and restores, and whatever happened to the index's own file.
It reads only what changed, and nobody can read the index who cannot read the store."""

import os
import re
import shutil
import sqlite3
from collections.abc import Callable, Generator, Iterator
from contextlib import closing, contextmanager
from datetime import date
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from pydantic import JsonValue, TypeAdapter
from returns.result import Result
from sqlalchemy import text as sql
from sqlalchemy.orm import Session

from lazar_library import word_index
from lazar_library.filters import SearchFilters, accepts, scope
from lazar_library.git_files import last_change, open_checkout, read_text
from lazar_library.local_search import search_local
from lazar_library.metadata import NOTE_KINDS, Status
from lazar_library.saving import put_record
from lazar_library.search import Catalog, RecordHit
from lazar_library.store import DB_FILE, open_session, write
from lazar_library.store_records import RecordFailure, RecordInput, delete
from tests.git_repository import Repository
from tests.host import CATALOG, LIBRARY, SEARCHABLE

INDEX_FILE = f"{DB_FILE}.words"
README = Path(__file__).parents[1] / "README.md"

_IDS = TypeAdapter(list[tuple[int]])
_TEXTS = TypeAdapter(list[tuple[int, str, str]])


type _Saved = Result[dict[str, JsonValue], RecordFailure]


def _put(session: Session, name: str, *, text: str, request: str, status: str = "draft") -> _Saved:
    note = RecordInput(
        collection="note",
        key=f"idea:{name}",
        title=name,
        text=text,
        data={"kind": "idea", "status": status},
    )
    return put_record(session, note, collections=LIBRARY.collections, request_key=request)


def _save(session: Session, name: str, *, text: str, request: str, status: str = "draft") -> int:
    saved = _put(session, name, text=text, request=request, status=status).unwrap()
    return TypeAdapter(int).validate_python(saved["id"])


def _found(session: Session, text: str) -> list[int]:
    answer = search_local(session, catalog=CATALOG, text=text, top_k=50).unwrap()
    return [hit.record_id for hit in answer.hits if isinstance(hit, RecordHit)]


def _reread(session: Session, asked: str) -> list[int]:
    """What SQLite's own ranking finds in a new index of every live note that is not hidden."""
    rows = session.execute(
        sql("""
            SELECT id, title, text FROM records WHERE deleted_at IS NULL AND id NOT IN
            (SELECT record_id FROM record_tags WHERE tag = 'status:superseded')
            ORDER BY collection, key
        """)
    )
    notes = _TEXTS.validate_python([tuple(row) for row in rows])
    ranked = _ranked_by_sqlite([f"{title}\n\n{text}" for _, title, text in notes], asked)
    return [notes[place][0] for place in ranked]


def _ranked_by_sqlite(texts: list[str], asked: str) -> list[int]:
    with closing(sqlite3.connect(":memory:")) as words:
        _ = words.execute(
            "CREATE VIRTUAL TABLE t USING fts5(text, tokenize='porter unicode61 remove_diacritics 2')"
        )
        _ = words.executemany("INSERT INTO t (rowid, text) VALUES (?, ?)", enumerate(texts))
        match = " OR ".join(f'"{word}"' for word in asked.split())
        rows = words.execute("SELECT rowid FROM t WHERE t MATCH ? ORDER BY rank, rowid", (match,))
        return [number for (number,) in _IDS.validate_python(rows.fetchall())]


@contextmanager
def _after(order: tuple[str, ...], *, folder: Path, blank: Path) -> Generator[Session]:
    """The blank store after these steps. `restore` puts the blank one back beside the index the
    last one left. A step's request key counts the steps like it in the store, so a program that
    repeats its work after a restore sends the same keys again."""
    until = order.index("restore") if "restore" in order else len(order)
    # A new file takes the store's place, as `backup restore --replace` does it.
    fresh = folder / "fresh"
    _ = shutil.copyfile(blank, fresh)
    _ = fresh.replace(folder / DB_FILE)
    with open_session(folder) as store:
        for step in order[:until]:
            used = store.session.scalar(
                sql("SELECT count(*) FROM requests WHERE request_key LIKE :step"),
                {"step": f"{step}%"},
            )
            _ = _STEPS[step](store.session, f"{step} {used}")
        if until == len(order):
            yield store.session
            return
    with _after(order[until + 1 :], folder=folder, blank=blank) as session:
        yield session


_STEPS: dict[str, Callable[[Session, str], object]] = {
    "mint": lambda session, key: _put(session, "drinks", text="Offer mint tea.", request=key),
    "coffee": lambda session, key: _put(session, "drinks", text="Offer coffee.", request=key),
    "hide": lambda session, key: _put(
        session, "drinks", text="Offer mint tea.", request=key, status="superseded"
    ),
    "other": lambda session, key: _put(session, "garden", text="Mint grows here.", request=key),
    "delete": lambda session, key: delete(session, "note", key="idea:drinks", request_key=key),
    "search": lambda session, _: _found(session, "mint"),
}
"""A deleted note refuses a save, and a missing one a deletion. Neither leaves a receipt."""
ORDERS = [order for length in range(1, 4) for order in product(("restore", *_STEPS), repeat=length)]


@pytest.fixture(scope="module")
def blank(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("blank")
    with open_session(folder) as store:
        _ = store.session.execute(sql("PRAGMA journal_mode"))
    return folder / DB_FILE


def _check_orders(blank: Path, folder: Path, *, orders: list[tuple[str, ...]]) -> None:
    for order in orders:
        with (
            TemporaryDirectory(dir=folder) as made,
            _after(order, folder=Path(made), blank=blank) as session,
        ):
            for asked in ("mint", "coffee"):
                assert _found(session, asked) == _reread(session, asked), order


def test_after_any_order_of_steps_a_search_answers_as_a_full_reread(
    blank: Path, tmp_path: Path
) -> None:
    _check_orders(blank, tmp_path, orders=ORDERS)


def test_a_restore_is_noticed_when_the_same_saves_are_sent_again(
    blank: Path, tmp_path: Path
) -> None:
    """The orders the spec of the index breaks on when it knows a receipt by its place alone, or by
    its place and key: the restored store fills up to the same length, with the same last key."""
    _check_orders(
        blank,
        tmp_path,
        orders=[
            ("mint", "search", "restore", "coffee"),
            ("other", "mint", "search", "restore", "coffee", "mint"),
            ("mint", "other", "search", "restore", "coffee", "other"),
            ("mint", "other", "search", "restore", "coffee", "other", "search", "delete"),
        ],
    )


def test_a_note_never_answers_to_the_words_of_a_deleted_one(blank: Path, tmp_path: Path) -> None:
    """The next text must not take the place that the newest one, now deleted, had in the index."""
    _check_orders(
        blank,
        tmp_path,
        orders=[
            ("coffee", "search", "delete", "search", "other"),
            ("coffee", "search", "mint", "search", "delete", "search", "other"),
        ],
    )


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


def _held(folder: Path) -> tuple[int, int, int]:
    """The index file's layout number, notes and texts."""
    with closing(sqlite3.connect(folder / INDEX_FILE)) as index:
        counts = (
            "PRAGMA user_version",
            "SELECT count(*) FROM notes",
            "SELECT count(*) FROM words_docsize",
        )
        [layout, notes, texts] = [index.execute(count).fetchall()[0][0] for count in counts]
        return layout, notes, texts


def _readme_in_git(home: Path) -> Catalog:
    repository = Repository(home)
    _ = repository.commit(
        {
            f"decisions/{at}.md": f"# {text}"
            for at, text in enumerate(re.split(r"\n## ", README.read_text())[1:])
        }
    )
    return Catalog(SEARCHABLE, repository.home)


def _git_sections(catalog: Catalog, filters: SearchFilters) -> list[tuple[str, str]]:
    wanted = scope(filters, NOTE_KINDS)
    [project] = catalog.git.projects
    checkout = open_checkout(catalog.git, project).unwrap()
    return [
        (path, section.text)
        for path, file in checkout.files.items()
        for text in (read_text(checkout, file).unwrap(),)
        if accepts(
            wanted,
            workspace=None,
            collection="git",
            tags=text.tags,
            day=text.status_day or last_change(checkout, path).unwrap().day,
        )
        for section in text.sections
    ]


def test_equal_words_rank_as_sqlite_ranks_the_texts_that_pass_the_filters(
    session: Session, tmp_path: Path
) -> None:
    """Real prose: the README's paragraphs as notes and its sections as Git files. Hidden and
    filtered texts must not weigh on the order of the others."""
    paragraphs = [text for text in README.read_text().split("\n\n") if text.strip()]
    statuses = ("draft", "accepted", "superseded")
    notes = {
        _save(session, f"{at:03}", text=text, request=str(at), status=statuses[at % 3]): (at, text)
        for at, text in enumerate(paragraphs)
    }
    catalog = _readme_in_git(tmp_path / "projects")
    for filters, shown in (
        (SearchFilters(), ("draft", "accepted")),
        (SearchFilters(status=Status.DRAFT), ("draft",)),
        (SearchFilters(own=False, author=None, collection="note"), ("draft", "accepted")),
        (SearchFilters(since=date(2999, 1, 1)), ()),
    ):
        kept = [
            (number, f"{at:03}\n\n{text}")
            for number, (at, text) in notes.items()
            if statuses[at % 3] in shown
        ]
        texts = [*kept, *_git_sections(catalog, filters)]
        for asked in ("store backup", "note", "search index searches", "key restore S3 bucket"):
            ranked = _ranked_by_sqlite([text for _, text in texts], asked)
            answer = search_local(
                session, catalog=catalog, text=asked, top_k=20, filters=filters
            ).unwrap()
            found = [
                hit.record_id if isinstance(hit, RecordHit) else hit.pointer.path
                for hit in answer.hits
            ]
            assert found == list(dict.fromkeys(texts[place][0] for place in ranked))[:20]


def test_a_search_reads_only_what_has_a_new_receipt(session: Session) -> None:
    """The promise that makes it fast. An edit behind the library's back is not seen, which shows
    that the note was not read again."""
    first = _save(session, "drinks", text="Offer mint tea.", request="1")
    assert _found(session, "mint") == [first]
    with write(session):
        _ = session.execute(sql("UPDATE records SET text = 'Offer coffee.'"))
    second = _save(session, "garden", text="Mint grows here.", request="2")
    assert sorted(_found(session, "mint")) == [first, second]
    assert _found(session, "coffee") == []


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE alembic_version SET version_num = version_num || '-next'",
        "CREATE TABLE extra (id INTEGER)",
    ],
)
def test_notes_that_a_migration_rewrites_are_read_again(tmp_path: Path, change: str) -> None:
    """A migration writes no receipts. It leaves another revision or another schema."""
    with open_session(tmp_path) as store:
        number = _save(store.session, "drinks", text="Offer mint tea.", request="1")
        assert _found(store.session, "coffee") == []
        with write(store.session):
            _ = store.session.execute(sql("UPDATE records SET text = 'Offer coffee.'"))
            _ = store.session.execute(sql(change))
        assert _found(store.session, "coffee") == [number]
        assert _found(store.session, "mint") == []


def _overwrite(path: Path, *, start: int, noise: bytes) -> None:
    with path.open("r+b") as file:
        _ = file.seek(start)
        _ = file.write(noise)


def _set_layout(path: Path) -> None:
    with closing(sqlite3.connect(path, autocommit=True)) as index:
        _ = index.execute("DROP TABLE notes")
        _ = index.execute("CREATE TABLE notes (id INTEGER)")
        _ = index.execute(f"PRAGMA user_version = {word_index.LAYOUT + 1}")


@pytest.mark.parametrize(
    "harm",
    [
        lambda path: path.unlink(),
        lambda path: path.write_bytes(b""),
        lambda path: path.write_bytes(b"not a database, " * 1000),
        lambda path: _overwrite(path, start=0, noise=b"\0" * 100),
        lambda path: _overwrite(path, start=4096, noise=b"\xff" * (path.stat().st_size - 4096)),
        lambda path: os.truncate(path, 4096 * 2),
        _set_layout,
    ],
    ids=["missing", "empty", "foreign", "no-header", "noise", "cut-short", "other-layout"],
)
def test_an_index_that_is_missing_damaged_or_of_another_version_is_made_again(
    tmp_path: Path, harm: Callable[[Path], object]
) -> None:
    with open_session(tmp_path) as store:
        numbers = {
            _save(store.session, str(at), text=f"Mint tea {at}.", request=str(at))
            for at in range(300)
        }
        assert set(_found(store.session, "300 299 mint")) < numbers
    good = _held(tmp_path)
    assert good == (word_index.LAYOUT, 300, 300)
    _ = harm(tmp_path / INDEX_FILE)
    with open_session(tmp_path) as store:
        for asked in ("mint", "299"):
            assert _found(store.session, asked) == _reread(store.session, asked)[:50]
    assert _held(tmp_path) == good


def test_a_search_answers_when_the_index_file_cannot_be_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(word_index, "LOCK_WAIT_SECONDS", 0.05)
    with open_session(tmp_path) as store:
        first = _save(store.session, "drinks", text="Offer mint tea.", request="1")
        assert _found(store.session, "mint") == [first]
        second = _save(store.session, "garden", text="Mint grows here.", request="2")
        with closing(sqlite3.connect(tmp_path / INDEX_FILE, autocommit=True)) as other:
            _ = other.execute("BEGIN IMMEDIATE")
            assert sorted(_found(store.session, "mint")) == [first, second]
        for file in tmp_path.glob(f"{INDEX_FILE}*"):
            file.unlink()
        (tmp_path / INDEX_FILE).mkdir()
        assert sorted(_found(store.session, "mint")) == [first, second]


def _modes(folder: Path) -> dict[str, int]:
    return {
        file.name.removeprefix(INDEX_FILE): file.stat().st_mode & 0o777
        for file in folder.glob(f"{INDEX_FILE}*")
    }


def test_nobody_can_read_the_index_who_cannot_read_the_store(tmp_path: Path) -> None:
    """The README's promise, for a new index, for a store whose mode changes later, and for an index
    that is made again in place. SQLite's own files beside the index hold its words too."""
    index = tmp_path / INDEX_FILE
    with open_session(tmp_path) as store:
        (tmp_path / DB_FILE).chmod(0o600)
        _ = _save(store.session, "drinks", text="Offer mint tea.", request="1")
        _ = _found(store.session, "mint")
        assert _modes(tmp_path) == {"": 0o600}
        with closing(sqlite3.connect(index)) as reader:
            _ = reader.execute("SELECT count(*) FROM notes").fetchall()
            for mode in (0o644, 0o600):
                (tmp_path / DB_FILE).chmod(mode)
                _ = _found(store.session, "mint")
                assert _modes(tmp_path) == {"": mode, "-wal": mode, "-shm": mode}
        _ = index.write_bytes(b"not a database, " * 1000)
        index.chmod(0o644)
        _ = _found(store.session, "mint")
        assert _held(tmp_path) == (word_index.LAYOUT, 1, 1)
        assert _modes(tmp_path) == {"": 0o600}


def test_an_index_that_others_can_read_and_that_cannot_be_narrowed_gets_no_new_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As when another user of the computer owns the index: only an owner may change a mode."""

    def refuse(path: Path, mode: int) -> None:
        raise PermissionError(f"not the owner of {path}, so no {mode:o}")

    with open_session(tmp_path) as store:
        first = _save(store.session, "drinks", text="Offer mint tea.", request="1")
        _ = _found(store.session, "mint")
        (tmp_path / DB_FILE).chmod(0o600)
        (tmp_path / INDEX_FILE).chmod(0o644)
        second = _save(store.session, "garden", text="Mint grows here.", request="2")
        monkeypatch.setattr(Path, "chmod", refuse)
        assert sorted(_found(store.session, "mint")) == [first, second]
        assert _held(tmp_path) == (word_index.LAYOUT, 1, 1)


def test_a_save_that_is_rolled_back_leaves_no_trace_in_the_index(tmp_path: Path) -> None:
    with open_session(tmp_path) as store, open_session(tmp_path) as other:
        kept = _save(store.session, "drinks", text="Offer mint tea.", request="1")
        assert _found(store.session, "mint") == [kept]
        with pytest.raises(ZeroDivisionError), write(store.session):
            _ = _save(store.session, "garden", text="Mint grows here.", request="2")
            assert len(_found(store.session, "mint")) == 2
            assert _held(tmp_path) == (word_index.LAYOUT, 1, 1)
            assert _found(other.session, "mint") == [kept]
            _ = 1 / 0
        assert _found(store.session, "mint") == [kept]


def test_texts_that_edits_leave_behind_never_pile_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(word_index, "SPARE_DOCS", 3)
    with open_session(tmp_path) as store:
        for at in range(20):
            number = _save(store.session, "drinks", text=f"Mint tea {at}.", request=str(at))
            assert _found(store.session, str(at)) == [number]
            assert _found(store.session, str(at - 1)) == []
            assert _held(tmp_path)[2] <= 2 * 1 + 3


def test_programs_that_search_other_collections_share_one_index(tmp_path: Path) -> None:
    reminders = Catalog(frozenset({"reminder"}), CATALOG.git)
    with open_session(tmp_path) as store:
        note = _save(store.session, "drinks", text="Offer mint tea.", request="1")
        reminder = put_record(
            store.session,
            RecordInput(
                collection="reminder",
                key="water",
                title="Water the mint",
                text="",
                data={"status": "open"},
            ),
            collections=LIBRARY.collections,
            request_key="2",
        ).unwrap()

        def ids(catalog: Catalog) -> list[int]:
            found = search_local(store.session, catalog=catalog, text="mint", top_k=5).unwrap()
            return sorted(hit.record_id for hit in found.hits if isinstance(hit, RecordHit))

        assert ids(reminders) == [reminder["id"]]
        assert _held(tmp_path)[1] == 1
        assert ids(CATALOG) == sorted([note, TypeAdapter(int).validate_python(reminder["id"])])
        _ = _save(store.session, "garden", text="Mint grows here.", request="3")
        assert ids(reminders) == [reminder["id"]]
        assert _held(tmp_path)[1] == 3
