"""The workspaces plan: a search narrowed to some workspaces finds nothing outside them, in every
mode and whatever the index answers, and ranks the notes inside them as though nothing else were
saved: in the order SQLite's own FTS5 gives the notes it may read alone."""

import itertools
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from returns.result import Failure, Success
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.index import index_records, record_document
from lazar_library.local_search import search_local
from lazar_library.saving import put_record
from lazar_library.search import Answer, RecordHit, SearchProblem, search
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini
from tests.host import CATALOG, LIBRARY, SEARCHABLE
from tests.library_namespace import MemoryService

WORKSPACES = (SHARED, "tea_room", "garden")
TEXTS = ("Mint grows by the old stone wall near the gate.", "Tea, tea, tea.", "Tea for two.")
"""The notes placed in every way. With only these three, "tea" is in most of them and BM25 gives it
almost no weight, so the note about mint comes first. Counted beside the garden's notes, "tea"
turns rare and the short note that holds it three times comes first: a corpus that counted notes
outside the asked workspaces changes the order."""
GARDEN = (
    "Coffee after dinner, with biscuits.",
    "Water the roses at dusk.",
    "Prune the apple tree in winter.",
    "Rake the leaves off the lawn.",
    "Mend the gate by the shed.",
    "Sow the beans in May.",
)
"""Notes kept in the garden in every placing, none holding a word of the query."""
QUERY = "mint tea"
NOTES = (*TEXTS, *GARDEN)
UNMATCHED = frozenset(range(len(TEXTS), len(NOTES)))
"""The notes that hold no word of the query, which only a search by meaning finds."""

ASKS: tuple[tuple[str, ...] | None, ...] = (
    None,
    *(
        subset
        for size in range(1, len(WORKSPACES) + 1)
        for subset in itertools.combinations(WORKSPACES, size)
    ),
)
LAYOUTS = tuple(
    (*placed, *(["garden"] * len(GARDEN)))
    for placed in itertools.product(WORKSPACES, repeat=len(TEXTS))
)
"""Which workspace holds each note: the first three in every way, 27 in all."""

type Scored = list[tuple[str, float]]


def _save(session: Session, number: int, *, workspace: str) -> None:
    note = RecordInput(
        collection="note",
        key=f"idea:{number}",
        title="",
        text=NOTES[number],
        data={"kind": "idea", "effective_on": "2026-11-01"},
    )
    saved = put_record(
        session,
        note,
        collections=LIBRARY.collections,
        request_key=f"{number}-{workspace}",
        workspace=workspace,
    )
    assert isinstance(saved, Success), saved


def _scored(session: Session, answer: Answer) -> Scored:
    keys = dict(session.execute(select(Record.id, Record.key)).tuples().all())
    return [(keys[hit.record_id], hit.score) for hit in answer.hits if isinstance(hit, RecordHit)]


def _poisoned(service: MemoryService) -> None:
    """Every workspace's namespace answers with every row, as one would that kept a moved note's
    old row, or that a broken write filled with another workspace's."""
    every = {row_id: row for held in service.held.values() for row_id, row in held.rows.items()}
    known = set().union(*(held.known_attributes for held in service.held.values()))
    for workspace in WORKSPACES:
        held = service.namespace(f"tea-notes.workspace.{workspace}")
        held.rows, held.known_attributes = dict(every), set(known)


def _fts5_order(session: Session, numbers: frozenset[int]) -> list[str]:
    """The order SQLite's own FTS5 `bm25()` gives the notes `numbers` that match the query, in an
    index that holds those notes alone: a reference outside the library's ranking code, with the
    tokenizer of the library's word index and the text each note is found by."""
    rows = session.scalars(select(Record).where(Record.key.in_([f"idea:{n}" for n in numbers])))
    with closing(sqlite3.connect(":memory:")) as index:
        _ = index.execute(
            "CREATE VIRTUAL TABLE t USING fts5(text, tokenize='porter unicode61 remove_diacritics 2')"
        )
        keys: dict[int, str] = {}
        for doc, row in enumerate(rows, start=1):
            keys[doc] = row.key
            _ = index.execute(
                "INSERT INTO t (rowid, text) VALUES (?, ?)", (doc, record_document(row).content)
            )
        found = index.execute(
            "SELECT rowid FROM t WHERE t MATCH 'mint OR tea' ORDER BY bm25(t), rowid"
        )
        return [keys[int(doc)] for (doc,) in found.fetchall()]


def test_a_narrowed_search_finds_only_its_workspaces_and_ranks_as_if_alone(
    tmp_path: Path,
) -> None:
    """Rule R1: a search narrowed to some workspaces returns no note outside them, in local,
    keyword and semantic search, even when every namespace answers with every row. Rule R2: local
    search ranks the notes it may read in the order SQLite's FTS5 `bm25()` gives an index holding
    only those notes. Its scores are fused ranks, so the order is what an answer shows of BM25. Checked
    for every placing of three notes in three workspaces beside six in the garden and every set of workspaces asked."""
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    for number, layout in enumerate(LAYOUTS):
        folder = tmp_path / str(number)
        folder.mkdir()
        with open_session(folder) as store:
            session, service = store.session, MemoryService()
            for text, workspace in enumerate(layout):
                _save(session, text, workspace=workspace)
            target = SearchIndex(service.index, client, dims=4)
            _ = index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal(1)).unwrap()
            _poisoned(service)
            for asked in ASKS:
                filters = SearchFilters(workspaces=asked)
                allowed = frozenset(
                    text
                    for text, workspace in enumerate(layout)
                    if asked is None or workspace in asked
                )
                case = (layout, asked)
                answers = {
                    "local": search_local(
                        session, catalog=CATALOG, text=QUERY, top_k=50, filters=filters
                    ),
                    "keyword": search(
                        session,
                        service.index,
                        catalog=CATALOG,
                        text=QUERY,
                        top_k=50,
                        filters=filters,
                    ),
                    "semantic": search(
                        session,
                        service.index,
                        catalog=CATALOG,
                        text=QUERY,
                        top_k=50,
                        filters=filters,
                        vector=[1.0, 1.0, 0.0, 0.0],
                    ),
                }
                empty = asked is not None and not set(asked) <= set(layout) | {SHARED}
                for mode, answer in answers.items():
                    if empty:
                        assert isinstance(answer, Failure), (case, mode)
                        assert answer.failure().code is SearchProblem.UNKNOWN_WORKSPACE
                        continue
                    found = _scored(session, answer.unwrap())
                    keys = sorted(key for key, _ in found)
                    reached = allowed if mode == "semantic" else allowed - UNMATCHED
                    assert keys == sorted(f"idea:{text}" for text in reached), (case, mode)
                if not empty:
                    local = [key for key, _ in _scored(session, answers["local"].unwrap())]
                    assert local == _fts5_order(session, allowed), case
