"""The library plan: a listing and a search share one date, no edited note vanishes, and
a search that could not run says why instead of answering with nothing."""

import sqlite3
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import JsonValue, TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from lazar_library.chunks import SearchChunkRow
from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.git_search import IndexState
from lazar_library.index import index_records
from lazar_library.metadata import Status
from lazar_library.ranking import FILLER_WORDS
from lazar_library.saving import put_record
from lazar_library.search import Answer, RecordHit, SearchProblem, search
from lazar_library.store import open_session, write
from lazar_library.store_records import RecordInput, delete, list_records
from lazar_library.store_records_models import Record
from lazar_library.vectors import SearchIndex
from tests.fakes import SHARED_NAMESPACE, FakeGemini
from tests.host import CATALOG, LIBRARY, SEARCHABLE
from tests.library_namespace import MemoryService

FEEDBACK = "Visitors said the pricing page hides the monthly price until checkout."
EVERYTHING = SearchFilters()


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


def _save(
    session: Session,
    key: str,
    *,
    text: str = FEEDBACK,
    occurred_at: str | None = None,
    **labels: JsonValue,
) -> None:
    value = RecordInput(
        collection="note",
        key=key,
        title=key,
        text=text,
        data={"kind": key.partition(":")[0], **labels},
        occurred_at=None if occurred_at is None else datetime.fromisoformat(occurred_at),
    )
    _ = put_record(
        session, value, collections=LIBRARY.collections, request_key=f"{key} {text}"
    ).unwrap()


def _index(session: Session, namespace: MemoryService) -> None:
    client = GeminiClient(api_key="test", post=FakeGemini(), sleep=lambda _: None)
    target = SearchIndex(namespace.index, client, dims=4)
    _ = index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10")).unwrap()


def _states(session: Session, answer: Answer) -> dict[str, IndexState]:
    keys = dict(session.execute(select(Record.id, Record.key)).tuples().all())
    return {keys[hit.record_id]: hit.state for hit in answer.hits if isinstance(hit, RecordHit)}


def test_list_and_search_agree_on_a_note_without_its_own_date(session: Session) -> None:
    namespace = MemoryService()
    created = {
        "research:undated": "2026-11-04T09:00:00+00:00",
        "research:older": "2026-09-30T09:00:00+00:00",
    }
    for key, moment in created.items():
        _save(session, key)
        with write(session):
            _ = session.execute(update(Record).where(Record.key == key).values(created_at=moment))
    _save(session, "research:holds-from", effective_on="2026-11-05")
    _save(session, "research:occurred", occurred_at="2026-11-06T23:30:00-05:00")
    _index(session, namespace)
    since, until = date(2026, 11, 1), date(2026, 11, 7)
    listed, _ = list_records(session, "note", since=since, until=until)
    window = SearchFilters(since=since, until=until)
    found = search(
        session, namespace.index, catalog=CATALOG, text="pricing", top_k=50, filters=window
    ).unwrap()
    expected = {"research:undated", "research:holds-from"}
    assert {str(row["key"]) for row in listed} == expected
    assert _states(session, found).keys() == expected


def test_an_edited_note_comes_back_as_it_is_now_and_an_unmatched_one_is_named(
    session: Session,
) -> None:
    namespace = MemoryService()

    def found(text: str) -> Answer:
        return search(session, namespace.index, catalog=CATALOG, text=text, top_k=50).unwrap()

    _save(session, "feedback:pricing")
    _index(session, namespace)
    _save(session, "feedback:pricing", text="Visitors now see the annual discount first.")
    _save(session, "feedback:onboarding", text="The import step loses the second file.")
    by_new = found("annual discount")
    assert _states(session, found("pricing checkout")) == {"feedback:pricing": IndexState.STALE}
    assert _states(session, by_new) == {"feedback:pricing": IndexState.STALE}
    assert by_new.records.total == 2
    assert by_new.records.unmatched == ("note/feedback:onboarding",)
    assert _states(session, found("import step")) == {"feedback:onboarding": IndexState.PENDING}
    for key in ("feedback:pricing", "feedback:onboarding"):
        _ = delete(session, "note", key=key, request_key=f"delete {key}").unwrap()
    gone = found("annual discount import step pricing checkout")
    assert (gone.hits, gone.records.total) == ((), 0)


def test_filters_combine_and_hide_logs_and_superseded_notes_until_asked(session: Session) -> None:
    namespace = MemoryService()
    _save(session, "feedback:kept", project="lighthouse", status="accepted")
    _save(session, "feedback:replaced", project="lighthouse", status="superseded")
    _save(session, "progress_log:first-week", project="lighthouse")
    _save(session, "feedback:elsewhere", project="teapot", status="accepted")
    _index(session, namespace)
    expected = (
        (EVERYTHING, {"feedback:kept", "feedback:elsewhere"}),
        (SearchFilters(project="lighthouse"), {"feedback:kept"}),
        (SearchFilters(kind="progress_log"), {"progress_log:first-week"}),
        (SearchFilters(status=Status.SUPERSEDED), {"feedback:replaced"}),
        (
            SearchFilters(project="lighthouse", kind="feedback", status=Status.ACCEPTED),
            {"feedback:kept"},
        ),
        (SearchFilters(project="teapot", since=date(2000, 1, 1)), {"feedback:elsewhere"}),
        (SearchFilters(project="teapot", until=date(2000, 1, 1)), set[str]()),
    )
    for filters, keys in expected:
        answer = search(
            session, namespace.index, catalog=CATALOG, text="pricing", top_k=50, filters=filters
        )
        assert _states(session, answer.unwrap()).keys() == keys, filters


def test_a_search_that_cannot_run_names_its_reason(session: Session) -> None:
    namespace = MemoryService()

    def problem(filters: SearchFilters) -> SearchProblem:
        asked = search(
            session, namespace.index, catalog=CATALOG, text="pricing", top_k=5, filters=filters
        )
        return asked.failure().code

    _save(session, "feedback:pricing")
    assert problem(EVERYTHING) is SearchProblem.INDEX_MISSING
    _index(session, namespace)
    assert problem(SearchFilters(project="no-such-project")) is SearchProblem.UNKNOWN_PROJECT
    assert problem(SearchFilters(kind="recipe")) is SearchProblem.UNKNOWN_KIND
    assert problem(SearchFilters(collection="recipes")) is SearchProblem.NOT_SEARCHABLE
    namespace.shared.down = True
    assert problem(EVERYTHING) is SearchProblem.INDEX_UNREACHABLE
    assert problem(SearchFilters(kind="feedback")) is SearchProblem.INDEX_UNREACHABLE


def _keys(session: Session, answer: Answer) -> list[str]:
    keys = dict(session.execute(select(Record.id, Record.key)).tuples().all())
    return [keys[hit.record_id] for hit in answer.hits if isinstance(hit, RecordHit)]


def _vector(namespace: MemoryService, text: str) -> list[float]:
    [row] = [row for row in namespace.rows().values() if text in str(row["content"])]
    return TypeAdapter(list[float]).validate_python(row["vector"])


def test_a_natural_question_puts_the_best_match_by_meaning_first(session: Session) -> None:
    """The first run against the real services put the lamp and the bicycle above the tea, because
    both hold "the" or "in"."""
    namespace = MemoryService()
    tea, lamp = "Offer mint tea after dinner.", "Mend the reading lamp by the window."
    bicycle = "The delivery bicycle gets a puncture every month on the gravel lane."
    for key, text in (("idea:tea", tea), ("idea:lamp", lamp), ("research:bicycle", bicycle)):
        _save(session, key, text=text)
    _index(session, namespace)
    _save(session, "idea:jar", text="What is in the jar by the door?")
    expected = (
        ("herbal drinks in the evening", tea, "idea:tea"),
        ("What's there to drink when it is late?", tea, "idea:tea"),
        ("is there a light we can fix", lamp, "idea:lamp"),
        ("What is it?", bicycle, "research:bicycle"),
    )
    for question, nearest, first in expected:
        answer = search(
            session,
            namespace.index,
            catalog=CATALOG,
            text=question,
            top_k=50,
            vector=_vector(namespace, nearest),
        ).unwrap()
        assert _keys(session, answer)[0] == first, question
        assert answer.records.unmatched == ("note/idea:jar",), question
    by_word = search(session, namespace.index, catalog=CATALOG, text="which jar", top_k=50).unwrap()
    assert _states(session, by_word) == {"idea:jar": IndexState.PENDING}


def test_filler_words_are_left_out_of_word_matching_for_a_fixed_vector(session: Session) -> None:
    """The vector stays fixed here. A filler word also changes the embedding, which this does not
    cover."""
    namespace = MemoryService()
    tea = "Offer mint tea after dinner."
    _save(session, "idea:tea", text=tea)
    _save(
        session,
        "research:headings",
        text=f"Keep these words in lower case in headings: {', '.join(sorted(FILLER_WORDS))}.",
    )
    _index(session, namespace)
    near = _vector(namespace, tea)

    def found(words: list[str], vector: list[float] | None) -> list[str]:
        text = " ".join(words)
        answer = search(
            session, namespace.index, catalog=CATALOG, text=text, top_k=50, vector=vector
        ).unwrap()
        return _keys(session, answer)

    for word in sorted(FILLER_WORDS):
        for form in (word, word.capitalize(), word.upper(), word.replace("'", "\u2019")):
            for place in range(3):
                question = ["herbal", "tea"]
                question.insert(place, form)
                assert found(question, near) == ["idea:tea", "research:headings"], question
                assert found(question, None) == ["idea:tea"], question
            assert found([form], near) == ["idea:tea", "research:headings"], form
    assert found(["the"], None) == ["research:headings"]


def test_any_number_of_hits_gives_the_first_hits_of_one_ranking(session: Session) -> None:
    """Bounded check: every number of hits a caller may ask for, 1 to 50. The long run log fills
    the first rows of the list by meaning, as one file's sections did in a live search where its
    first five hits were not the first five of thirty."""
    namespace = MemoryService()
    runs = " ".join(
        f"Night build {night} took {30 + night % 17} minutes on runner {night % 4}."
        for night in range(700)
    )
    _save(session, "research:night-builds", text=runs)
    for number in range(12):
        words = " ".join(("red", "check", "main", "runner", "fix")[: 1 + number % 5])
        _save(session, f"research:check-{number}", text=f"Note {number} on the {words}.")
    _index(session, namespace)
    near = _vector(namespace, "Night build 0 took")

    def first(top_k: int) -> list[str]:
        answer = search(
            session,
            namespace.index,
            catalog=CATALOG,
            text="red check main fix",
            top_k=top_k,
            vector=near,
        ).unwrap()
        return _keys(session, answer)

    widest = first(50)
    assert len(widest) == 13
    for top_k in range(1, 51):
        assert first(top_k) == widest[:top_k], top_k


def test_a_search_naming_more_candidates_than_sqlite_binds_keeps_every_one(
    session: Session,
) -> None:
    """Every list asks for 200 rows per namespace, so a search can name more candidate notes than
    one SQLite statement may bind. Here the limit is lowered to 20 values and 30 notes match."""
    namespace = MemoryService()
    for number in range(30):
        _save(session, f"feedback:{number}", text=f"{FEEDBACK} Visit {number}.")
    _index(session, namespace)
    driver = session.connection().connection.driver_connection
    assert isinstance(driver, sqlite3.Connection)
    _ = driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)
    answer = search(session, namespace.index, catalog=CATALOG, text="pricing", top_k=50).unwrap()
    assert len(_keys(session, answer)) == 30


def test_a_semantic_search_over_the_binding_limit_still_names_a_notes_section(
    session: Session,
) -> None:
    """A search by meaning reads the section of every note the vectors found before it keeps the
    hits asked for. With SQLite's limit lowered to 20 values, 25 notes and a split note are found,
    and the split note still names the section its best chunk came from."""
    namespace = MemoryService()
    runs = " ".join(f"Night build {night} took {30 + night % 17} minutes." for night in range(700))
    repair = "Whoever's push turned main red repairs it before anything else lands."
    _save(session, "research:main", text=f"## Night builds\n{runs}\n\n## Red checks\n{repair}")
    for number in range(25):
        _save(session, f"feedback:{number}", text=f"{FEEDBACK} Visit {number}.")
    _index(session, namespace)
    last, section = session.execute(
        select(SearchChunkRow.chunk, SearchChunkRow.section)
        .where(SearchChunkRow.doc_id == "record:1")
        .order_by(SearchChunkRow.chunk.desc())
        .limit(1)
    ).one()
    assert section
    row = namespace.rows()[f"{SHARED_NAMESPACE}/record:1#{last}"]
    near = TypeAdapter(list[float]).validate_python(row["vector"])
    driver = session.connection().connection.driver_connection
    assert isinstance(driver, sqlite3.Connection)
    _ = driver.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)
    answer = search(
        session, namespace.index, catalog=CATALOG, text="", top_k=1, vector=near
    ).unwrap()
    [hit] = answer.hits
    assert isinstance(hit, RecordHit)
    assert hit.section == section
