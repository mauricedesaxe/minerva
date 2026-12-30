"""The plan for free word search: it needs no account, takes the same filters and dates and refuses
the same requests as a search of the index, follows every edit, and keeps no index of its own."""

from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import NamedTuple

import pytest
from pydantic import JsonValue
from sqlalchemy import select
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.git_files import GitHome
from lazar_library.git_search import IndexState
from lazar_library.index import index_records
from lazar_library.local_search import search_local
from lazar_library.metadata import GitKind, Status
from lazar_library.saving import put_record
from lazar_library.search import (
    Answer,
    Catalog,
    GitHit,
    RecordHit,
    SearchProblem,
    search,
)
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput, delete
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini
from tests.git_repository import Repository
from tests.host import CATALOG, LIBRARY, SEARCHABLE, snapshot
from tests.library_namespace import MemoryNamespace


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


class Note(NamedTuple):
    kind: str = "idea"
    status: str | None = None
    project: str | None = None
    day: date = date(2026, 11, 1)
    author: str | None = None
    own: bool = False


PLAIN = Note()


def _save(session: Session, name: str, *, text: str, note: Note = PLAIN) -> str:
    labels: dict[str, JsonValue] = {
        "kind": note.kind,
        "effective_on": note.day.isoformat(),
        **({} if note.status is None else {"status": note.status}),
        **({} if note.project is None else {"project": note.project}),
    }
    value = RecordInput(
        collection="note",
        key=f"{note.kind}:{name}",
        title=name,
        text=text,
        data=labels,
        author=note.author,
        own=note.own,
        occurred_at=datetime.fromisoformat("2026-12-24T12:00:00Z"),
    )
    _ = put_record(
        session, value, collections=LIBRARY.collections, request_key=f"{name} {text}"
    ).unwrap()
    return value.key


def _keys(session: Session, answer: Answer) -> list[str]:
    keys = dict(session.execute(select(Record.id, Record.key)).tuples().all())
    return [keys[hit.record_id] for hit in answer.hits if isinstance(hit, RecordHit)]


def _found(session: Session, text: str, *, filters: SearchFilters | None = None) -> list[str]:
    """The keys of the matching notes, best first."""
    answer = search_local(session, catalog=CATALOG, text=text, top_k=50, filters=filters)
    return _keys(session, answer.unwrap())


type Place = tuple[str, str, str, IndexState]
SECOND = date(2026, 11, 2)
NOTES = [
    Note(kind, status, project, day, author, own)
    for kind, status, project, day, (author, own) in product(
        ("feedback", "progress_log"),
        (None, "accepted", "superseded"),
        (None, "teahouse"),
        (date(2026, 11, 1), SECOND),
        ((None, False), ("@AdaExample", True)),
    )
]


def _passes(note: Note, asked: SearchFilters) -> bool:
    """The README's words: a search leaves out progress logs and superseded notes unless it asks for
    that kind or status. `since` takes that day too, and `until` does not."""
    return (
        note.kind == (asked.kind or "feedback")
        and (note.status == asked.status if asked.status else note.status != "superseded")
        and asked.project in (None, note.project)
        and (asked.since is None or note.day >= asked.since)
        and (asked.until is None or note.day < asked.until)
        and (asked.author is None or note.author == "@AdaExample")
        and asked.own in (None, note.own)
    )


def test_every_mix_of_filters_finds_the_same_notes_here_as_in_the_index(session: Session) -> None:
    keys = {
        _save(session, str(at), text="Mint tea.", note=note): note for at, note in enumerate(NOTES)
    }
    namespace = MemoryNamespace()
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    target = SearchIndex(namespace, client, dims=4)
    _ = index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal(1)).unwrap()
    for kind, status, project, since, until, author, own in product(
        (None, "feedback", "progress_log"),
        (None, Status.ACCEPTED, Status.SUPERSEDED),
        (None, "teahouse"),
        (None, SECOND),
        (None, SECOND),
        (None, "adaexample"),
        (None, True, False),
    ):
        asked = SearchFilters(
            kind=kind,
            status=status,
            project=project,
            since=since,
            until=until,
            author=author,
            own=own,
        )
        expected = {key for key, note in keys.items() if _passes(note, asked)}
        indexed = search(
            session, namespace, catalog=CATALOG, text="mint", top_k=50, filters=asked
        ).unwrap()
        assert set(_found(session, "mint", filters=asked)) == expected, asked
        assert set(_keys(session, indexed)) == expected, asked


def test_a_search_follows_each_save_edit_and_deletion_at_once(session: Session) -> None:
    key = _save(session, "drinks", text="Offer mint tea after dinner.")
    answer = search_local(session, catalog=CATALOG, text="mint", top_k=50).unwrap()
    assert _keys(session, answer) == [key]
    assert [hit.state for hit in answer.hits] == [IndexState.CURRENT]
    _ = _save(session, "drinks", text="Offer coffee after dinner.")
    assert _found(session, "mint") == []
    assert _found(session, "coffee") == [key]
    _ = delete(session, "note", key=key, request_key="gone").unwrap()
    assert _found(session, "coffee") == []


def test_a_search_leaves_nothing_in_the_store(tmp_path: Path) -> None:
    with open_session(tmp_path) as store:
        _ = _save(store.session, "drinks", text="Offer mint tea after dinner.")
    before = snapshot(tmp_path)
    with open_session(tmp_path) as store:
        assert _found(store.session, "mint") == ["idea:drinks"]
    assert snapshot(tmp_path) == before


def test_words_match_as_a_person_means_them(session: Session) -> None:
    _ = _save(session, "short", text="Mint tea for visitors.")
    _ = _save(
        session, "long", text="Mint grows by the wall, " + "and the gardener waters it. " * 20
    )
    _ = _save(session, "cafe", text="The café near O'Brien street does not open.")
    expected = {
        "mint tea": ["idea:short", "idea:long"],
        "mints": ["idea:short", "idea:long"],
        "the visitor's teas": ["idea:short"],
        "Visitor\u2019s": ["idea:short"],
        "CAFE": ["idea:cafe"],
        "o'brien": ["idea:cafe"],
        "the": ["idea:long", "idea:cafe"],
        "coffee": [],
        "_ ?!": [],
        "?!": [],
    }
    assert {query: _found(session, query) for query in expected} == expected


def test_a_query_never_acts_as_search_syntax(session: Session) -> None:
    _ = _save(session, "short", text="Mint tea and biscuits, not coffee.")
    _ = _save(session, "lamp", text="Mend the reading lamp.")
    for query in (
        'mint" OR "lamp',
        "mint NOT tea",
        "AND NOT",
        "text: mint*",
        "NEAR(mint lamp)",
        "-mint ^(",
    ):
        assert "idea:short" in _found(session, query), query
    many = " ".join(f"word{number}" for number in range(5000))
    assert _found(session, f"{many} lamp") == ["idea:lamp"]


def test_a_search_that_cannot_run_gives_the_same_reason_as_the_index_does(
    session: Session,
) -> None:
    refused = (
        (SearchFilters(project="no-such-project"), SearchProblem.UNKNOWN_PROJECT),
        (SearchFilters(kind="recipe"), SearchProblem.UNKNOWN_KIND),
        (SearchFilters(collection="recipes"), SearchProblem.NOT_SEARCHABLE),
    )
    for filters, problem in refused:
        found = search_local(session, catalog=CATALOG, text="mint", top_k=5, filters=filters)
        assert found.failure().code is problem


DECISION = """# Serve loose leaf

Status: accepted (2026-11-20)

## Why
Bags taste flat.

## Choice
Buy loose leaf from the harbour market.
"""


def test_a_git_file_is_found_by_its_best_section_and_a_missing_checkout_is_named(
    session: Session, tmp_path: Path
) -> None:
    repository = Repository(tmp_path / "projects")
    sha = repository.commit(
        {"decisions/tea.md": DECISION, "acts/one.dialogue": "~ pier\nKeeper: The harbour sleeps."}
    )
    _ = _save(session, "stall", text="The harbour market opens at nine.")

    def places(answer: Answer) -> list[Place]:
        return [
            (hit.pointer.path, hit.pointer.heading, hit.pointer.git_sha, hit.state)
            for hit in answer.hits
            if isinstance(hit, GitHit)
        ]

    def answered(catalog: Catalog, filters: SearchFilters | None = None) -> Answer:
        return search_local(
            session, catalog=catalog, text="harbour market", top_k=50, filters=filters
        ).unwrap()

    catalog = Catalog(SEARCHABLE, repository.home)
    answer = answered(catalog)
    decision = ("decisions/tea.md", "Choice", sha, IndexState.CURRENT)
    act = ("acts/one.dialogue", "pier", sha, IndexState.CURRENT)
    assert _keys(session, answer) == ["idea:stall"]
    assert places(answer) == [decision, act]
    assert answer.git["teapot"].commit == sha

    dated = date(2026, 11, 20)
    committed = date(2026, 11, 25)
    narrowed: tuple[tuple[SearchFilters, list[Place]], ...] = (
        (SearchFilters(kind=GitKind.DECISION, status=Status.ACCEPTED, since=dated), [decision]),
        (SearchFilters(project="teapot", until=dated), []),
        (SearchFilters(project="teapot", since=committed), [act]),
        (SearchFilters(author="adaexample"), []),
    )
    for filters, expected in narrowed:
        assert places(answered(catalog, filters)) == expected, filters

    away = Catalog(SEARCHABLE, GitHome(tmp_path / "elsewhere", repository.home.projects))
    missing = answered(away)
    assert (_keys(session, missing), places(missing)) == (["idea:stall"], [])
    assert missing.git["teapot"].unavailable == "No checkout of teapot on this computer."


def test_a_repeated_record_is_returned_once(session: Session) -> None:
    _ = _save(session, "first", text="Mint tea.")
    _ = _save(session, "again", text="Mint tea, mint tea.")
    catalog = Catalog(SEARCHABLE, GitHome(), repeats=lambda rows: {row.id: 1 for row in rows})
    answer = search_local(session, catalog=catalog, text="mint", top_k=50).unwrap()
    assert _keys(session, answer) == ["idea:again"]
