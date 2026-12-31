"""A restored store and its search index: what the store says was sent may no longer be there."""

import itertools
from decimal import Decimal
from pathlib import Path

from pydantic import TypeAdapter
from sqlalchemy.orm import Session

from lazar_library.gemini import GeminiClient
from lazar_library.runs import IndexRun, index_all
from lazar_library.store import DB_FILE, copy_committed, open_session
from lazar_library.store_records import RecordInput, delete, put
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini
from tests.host import LIBRARY
from tests.library_namespace import MemoryNamespace, MemoryService

_VECTOR = TypeAdapter(list[float])
_BODY = " ".join(["The kettle sings."] * 60)
_PARAGRAPHS = "\n\n".join(f"## Part {part}\n\n{_BODY}" for part in range(9))
_FIRST_PARTS = f"Part 0\n\n{_BODY}" + "".join(f"\n\nPart {part}\n{_BODY}" for part in range(1, 5))
_LAST_PARTS = f"Part 5\n\n{_BODY}" + "".join(f"\n\nPart {part}\n{_BODY}" for part in range(6, 9))

type _Held = dict[str, tuple[str, str]]
"""Each row's id, with the text it shows a word search and the section its vector was made from.
A split note shows its whole text once, on its first row."""
_SHORT: _Held = {"record:1": ("Ink is plentiful.", "Ink is plentiful.")}
_MILL: _Held = {"record:2": ("The mill burned.", "The mill burned.")}
_LONG: _Held = {"record:2": (_PARAGRAPHS, _FIRST_PARTS), "record:2#1": ("", _LAST_PARTS)}
_LATER: _Held = {
    "record:3": ("Written after most backups.", "Written after most backups."),
}
_SCARCE: _Held = {"record:1": ("Ink is scarce.", "Ink is scarce.")}
_EDITS: tuple[tuple[str, str | None, _Held], ...] = (
    ("research:short", "Ink is scarce.", _SCARCE),
    ("research:long", _PARAGRAPHS, _SCARCE | _LONG),
    ("research:short", "Ink is plentiful.", _SHORT | _LONG),
    ("research:long", "The mill burned.", _SHORT | _MILL),
    ("research:short", None, _MILL),
    ("research:later", "Written after most backups.", _MILL | _LATER),
)
"""Each note's next text, or None to delete it, and what the index has to hold then: a split note
that shrinks, a deletion, a new id."""


def _run(
    session: Session, service: MemoryService, *, gemini: FakeGemini, rebuild: bool = False
) -> IndexRun:
    target = SearchIndex(service.index, GeminiClient("test", post=gemini), dims=4)
    return index_all(session, target, library=LIBRARY, max_usd=Decimal(1), rebuild=rebuild)


def test_a_rebuild_gives_the_index_a_restored_store_needs(tmp_path: Path) -> None:
    """Rule: after a rebuild, the index holds the rows of the store's live records and no other,
    and nothing already embedded is paid for again. Checked for a backup taken
    before and after every edit, against an index that is gone and against one that ran ahead, with
    each write of the rebuild made to fail once and an ordinary run after it. A store with no
    record yet has nothing to carry the mark of an unfinished rebuild, so there the rebuild itself
    is run again."""
    live, service, embedder = tmp_path / "live", MemoryService(), FakeGemini()
    namespace = service.shared
    live.mkdir()
    expected: list[dict[str, dict[str, object]]] = [{}]
    with open_session(live) as store:
        (tmp_path / "0").mkdir()
        copy_committed(live / DB_FILE, tmp_path / "0" / DB_FILE)
        for step, (key, text, _) in enumerate(_EDITS, start=1):
            if text is None:
                _ = delete(store.session, "note", key=key, request_key=f"{key}@{step}").unwrap()
            else:
                note = RecordInput(collection="note", key=key, title="", text=text, data={})
                _ = put(store.session, note, request_key=f"{key}@{step}").unwrap()
            _ = _run(store.session, service, gemini=embedder)
            expected.append(dict(namespace.rows))
            (tmp_path / str(step)).mkdir()
            copy_committed(live / DB_FILE, tmp_path / str(step) / DB_FILE)
    due: list[_Held] = [{}, *(held for _, _, held in _EDITS)]
    broken = 0
    for step, held in itertools.product(range(len(expected)), ({}, expected[-1])):
        for broken_write in itertools.count(1):
            restored_service, gemini = MemoryService(), FakeGemini()
            index = restored_service.shared
            if held:
                index.rows, index.known_attributes = dict(held), set(namespace.known_attributes)
            index.failing_writes = {broken_write}
            restored = tmp_path / f"{step}-{bool(held)}-{broken_write}"
            restored.mkdir()
            copy_committed(tmp_path / str(step) / DB_FILE, restored / DB_FILE)
            with open_session(restored) as store:
                run = _run(store.session, restored_service, gemini=gemini, rebuild=True)
                broke = run.stopped is not None
                if broke:
                    run = _run(store.session, restored_service, gemini=gemini, rebuild=step == 0)
            case = (step, bool(held), broken_write)
            assert (run.stopped, run.pending, run.embedded, run.deleted) == (None, 0, 0, 0), case
            assert _held(index, embedder.embedded) == due[step], case
            assert index.rows == expected[step], case
            assert gemini.calls == 0, case
            if not broke:
                break
            broken += 1
    assert broken >= 2 * len(expected), "a rebuild has a delete and at least one write to break"


def _held(index: MemoryNamespace, embedded: list[str]) -> _Held:
    """`FakeGemini` starts each vector with its text's length, which differs for every text here."""
    sections = {len(text): text for text in embedded}
    assert len(sections) == len(set(embedded))
    return {
        name: (str(row["content"]), sections[int(_VECTOR.validate_python(row["vector"])[0])])
        for name, row in index.rows.items()
    }
