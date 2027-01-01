"""The library's rules, checked over every case up to a stated bound on the real code.

Each comes from the library plan: one date for a listing and a search, no note that goes
missing unsaid, receipts that give back what was saved, and a Git index that mirrors Git. The
delete tool's goal adds one: a delete keeps every version, and its request key answers the same.
"""

import itertools
from collections import Counter
from collections.abc import Iterator
from datetime import date, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest
from pydantic import JsonValue
from returns.result import Failure
from sqlalchemy import update
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.git_index import index_git
from lazar_library.index import index_records
from lazar_library.library import Library
from lazar_library.saving import delete_record
from lazar_library.search import RecordHit, search
from lazar_library.store import open_session, write
from lazar_library.store_records import (
    RecordInput,
    delete,
    get,
    list_records,
    put,
    versions,
)
from lazar_library.store_records_models import Record, RecordVersion, StoreRequest
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import LIBRARY_NAMESPACE, FakeGemini
from tests.git_repository import PROJECT, Repository
from tests.host import CATALOG, SEARCHABLE
from tests.library_namespace import MemoryService


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


def _target(namespace: MemoryService, gemini: FakeGemini | None = None) -> SearchIndex:
    client = GeminiClient(api_key="test", post=gemini or FakeGemini(), sleep=lambda _: None)
    return SearchIndex(namespace.index, client, dims=4)


def _save(
    session: Session,
    key: str,
    *,
    data: dict[str, JsonValue],
    text: str = "pricing",
    tags: tuple[str, ...] = (),
    occurred_at: datetime | None = None,
    step: int = 0,
) -> None:
    value = RecordInput(
        collection="note",
        key=key,
        title="",
        text=text,
        data=data,
        tags=tags,
        occurred_at=occurred_at,
    )
    _ = put(session, value, request_key=f"{key}@{step}").unwrap()


def _index_all(session: Session, namespace: MemoryService) -> None:
    target = _target(namespace)
    while (
        index_records(session, target, searchable=SEARCHABLE, max_usd=Decimal("0.10"))
        .unwrap()
        .upserted
    ):
        pass


_OCCURRED = {
    None: None,
    "2026-11-02T00:00:00+00:00": date(2026, 11, 2),
    "2026-11-02T23:59:59.999999+00:00": date(2026, 11, 2),
    "2026-11-03T01:30:00+02:00": date(2026, 11, 2),
    "2026-11-02T22:30:00-05:00": date(2026, 11, 3),
}
"""Moments beside a day's edge, each with its UTC day."""
_HOLDS_FROM = (None, date(2026, 11, 1), date(2026, 11, 3))
_CREATED = {
    "2026-11-01T23:59:59+00:00": date(2026, 11, 1),
    "2026-11-04T00:00:00+00:00": date(2026, 11, 4),
}
_DAYS = (None, *(date(2026, 11, day) for day in range(1, 6)))


def test_a_listing_and_a_search_hold_the_same_notes_for_every_window(session: Session) -> None:
    """Rule: for any since and until, a listing and a search agree, and a note counts on
    the day it holds from, else the UTC day it occurred, else the one it was saved."""
    namespace, days = MemoryService(), dict[str, date]()
    cases = itertools.product(_OCCURRED.items(), _HOLDS_FROM, _CREATED.items())
    for number, ((occurred, occurred_day), holds_from, (created, created_day)) in enumerate(cases):
        key = f"research:{number}"
        data: dict[str, JsonValue] = {"kind": "research"}
        if holds_from is not None:
            data["effective_on"] = holds_from.isoformat()
        moment = None if occurred is None else datetime.fromisoformat(occurred)
        _save(session, key, data=data, occurred_at=moment)
        with write(session):
            _ = session.execute(update(Record).where(Record.key == key).values(created_at=created))
        days[key] = holds_from or occurred_day or created_day
    assert len(days) == 30
    names = {row.id: row.key for row in session.query(Record)}
    for indexed in (False, True):
        if indexed:
            _index_all(session, namespace)
        else:
            namespace.shared.known_attributes |= {"tags", "published_at", "collection", "chunk"}
        for since, until in itertools.product(_DAYS, _DAYS):
            expected = {
                key
                for key, day in days.items()
                if (since is None or day >= since) and (until is None or day < until)
            }
            listed, _ = list_records(session, "note", since=since, until=until, limit=50)
            answer = search(
                session,
                namespace.index,
                catalog=CATALOG,
                text="pricing",
                top_k=50,
                filters=SearchFilters(since=since, until=until),
            ).unwrap()
            found = {names[hit.record_id] for hit in answer.hits if isinstance(hit, RecordHit)}
            assert {str(row["key"]) for row in listed} == expected, (since, until)
            assert found == expected, (since, until, indexed)


type _Labels = tuple[str, str, str | None, str]
_LABELS: tuple[_Labels, ...] = tuple(
    itertools.product(
        ("teapot", "lighthouse"),
        ("feedback", "progress_log"),
        (None, "superseded"),
        ("pricing", "harbour"),
    )
)
_FILTERS = tuple(
    itertools.product((None, "teapot"), (None, "feedback", "progress_log"), (None, "superseded"))
)


def _tags(labels: _Labels) -> tuple[str, ...]:
    project, kind, status, _ = labels
    named = (f"project:{project}", f"kind:{kind}")
    return named if status is None else (*named, f"status:{status}")


def _wanted(labels: _Labels, asked: tuple[str | None, str | None, str | None]) -> bool:
    """The library plan's words: a note must match every filter given, and a progress log or a superseded
    note shows only when its kind or status is asked for."""
    named, (project, kind, status) = labels[:3], asked
    return (
        project in (None, named[0])
        and (kind == named[1] or (kind is None and named[1] != "progress_log"))
        and (status == named[2] or (status is None and named[2] != "superseded"))
    )


def test_no_matching_note_goes_missing_unsaid_whatever_was_edited(session: Session) -> None:
    """Rule: whatever a note was when it was indexed and whatever it became, a search returns it
    or names it as waiting exactly when it matches now, and never returns one that does not."""
    namespace, now = MemoryService(), dict[str, _Labels]()
    before: list[_Labels | None] = [None, *_LABELS]
    cases = list(enumerate(itertools.product(before, _LABELS)))
    for number, (old, _) in cases:
        if old is not None:
            data: dict[str, JsonValue] = {"kind": old[1]}
            _save(session, f"research:{number}", data=data, text=old[3], tags=_tags(old))
    _index_all(session, namespace)
    for number, (old, new) in cases:
        key = f"research:{number}"
        now[key] = new
        if old != new:
            _save(session, key, data={"kind": new[1]}, text=new[3], tags=_tags(new), step=1)
    assert len(now) == 272
    rows = {row.id: row for row in session.query(Record)}
    for asked in _FILTERS:
        project, kind, status = asked
        filters = SearchFilters.model_validate(
            {"project": project, "kind": kind, "status": status}, strict=False
        )
        answer = search(
            session, namespace.index, catalog=CATALOG, text="pricing", top_k=300, filters=filters
        ).unwrap()
        found = {rows[hit.record_id].key for hit in answer.hits if isinstance(hit, RecordHit)}
        named = {name.removeprefix("note/") for name in answer.records.unmatched}
        matching = {key for key, labels in now.items() if _wanted(labels, asked)}
        settled = {row.key for row in rows.values() if row.indexed_version == row.version}
        assert found | named <= matching, asked
        assert {key for key in matching if now[key][3] == "pricing"} <= found, asked
        assert matching - settled <= found | named, asked


def test_every_receipt_gives_back_what_its_write_saved(session: Session) -> None:
    """Rule: after any later writes, a retried request answers with the record as that request
    saved it, or with the deleted record once it is deleted."""
    count = 0
    for steps in itertools.product(("first", "second", "delete"), repeat=4):
        key, saved = f"research:{'-'.join(steps)}", list[tuple[RecordInput, dict[str, JsonValue]]]()
        removed: dict[str, JsonValue] | None = None
        for number, step in enumerate(steps):
            request_key = f"{key}@{number}"
            if step == "delete":
                done = delete(session, "note", key=key, request_key=request_key)
                assert isinstance(done, Failure) == (removed is not None or not saved)
                removed = removed or (None if isinstance(done, Failure) else done.unwrap())
                if removed is not None:
                    break
                continue
            value = RecordInput(
                collection="note",
                key=key,
                title=step,
                text=f"{step} {number}",
                data={},
                tags=(step,),
            )
            saved.append((value, put(session, value, request_key=request_key).unwrap()))
            requests = [name for name, item in enumerate(steps[: number + 1]) if item != "delete"]
            for position, (again, result) in zip(requests, saved, strict=True):
                replay = put(session, again, request_key=f"{key}@{position}").unwrap()
                assert replay == result, steps
                count += 1
        if removed is not None:
            requests = [name for name, item in enumerate(steps) if item != "delete"]
            for position, (again, _) in zip(requests, saved, strict=False):
                assert put(session, again, request_key=f"{key}@{position}").unwrap() == removed
                count += 1
    assert count > 200


_NOTES = Library().collections
_DELETE_STEPS = ("save", "delete", "delete the version read", "delete an older version", "repeat")


def _held(session: Session, key: str) -> tuple[object, ...]:
    """Everything the store holds for one key: its row, its versions and its receipts."""
    row = session.query(Record).filter_by(key=key).one_or_none()
    if row is None:
        return ()
    kept = session.query(RecordVersion).filter_by(record_id=row.id)
    receipts = session.query(StoreRequest).filter_by(record_id=row.id)
    return (
        (row.version, row.text, row.deleted_at, row.saved_by, row.updated_at),
        sorted((saved.version, saved.snapshot) for saved in kept),
        sorted((receipt.request_key, receipt.outcome) for receipt in receipts),
    )


def test_a_delete_keeps_every_version_and_its_request_key_answers_the_same(
    session: Session,
) -> None:
    """Rule, from the delete tool's goal: a delete removes a record only when it names no version
    or the one it replaces, keeps every version before it and a tombstone one past them, and a
    delete repeated with its request key answers as it first did and changes nothing."""
    seen = Counter[str]()
    for number, steps in enumerate(itertools.product(_DELETE_STEPS, repeat=4)):
        key, texts, gone = f"research:{number}", list[str](), False
        remove = partial(delete_record, session, "note", key=key, collections=_NOTES, caller="ada")
        deleted: list[tuple[str, int | None, dict[str, JsonValue]]] = []
        for position, step in enumerate(steps):
            request_key, version = f"{key}@{position}", len(texts) + gone

            if step == "save":
                value = RecordInput(
                    collection="note", key=key, title="", text=f"{step} {position}", data={}
                )
                saved = put(session, value, request_key=request_key)
                assert isinstance(saved, Failure) == gone, steps
                texts += [] if gone else [value.text]
                seen["refused a save" if gone else "saved"] += 1
            elif step == "repeat":
                before = _held(session, key)
                for request, expected, answer in deleted:
                    assert (
                        remove(request_key=request, expected_version=expected).unwrap() == answer
                    ), steps
                    other = remove(request_key=request, expected_version=(expected or version) + 1)
                    assert other.failure().code == "request_conflict", steps
                    seen["repeated"] += 1
                assert _held(session, key) == before, steps
            else:
                expected = {"delete": None, "delete the version read": version}.get(
                    step, version - 1
                )
                done = remove(request_key=request_key, expected_version=expected)
                if not texts or gone:
                    assert done.failure().code == "missing", steps
                    seen["missing"] += 1
                elif expected not in (None, version):
                    assert done.failure().code == "version_conflict", steps
                    seen["version_conflict"] += 1
                else:
                    tombstone = done.unwrap()
                    assert (tombstone["version"], tombstone["text"]) == (version + 1, texts[-1])
                    assert (tombstone["saved_by"], tombstone["deleted_at"] is None) == (
                        "ada",
                        False,
                    )
                    deleted.append((request_key, expected, tombstone))
                    gone = True
                    seen[step] += 1
            now = len(texts) + gone
            assert (get(session, "note", key=key, workspace=SHARED) is None) == (gone or not texts)
            kept = versions(session, "note", key=key, workspace=SHARED)[0]
            assert kept == list(range(now, 0, -1)), steps
            for one, text in enumerate(texts, start=1):
                found = get(session, "note", key=key, version=one, workspace=SHARED)
                assert found is not None
                assert found["text"] == text, steps
    assert set(seen) == {
        "saved",
        "refused a save",
        "missing",
        "version_conflict",
        "delete",
        "delete the version read",
        "repeated",
    }, seen


_SHORT = "# Ink\n\nInk is scarce."
_LONG = "# Ink\n\nInk is scarce.\n\n## Why\n\nThe mill burned.\n\n## Since\n\nLast winter."
_EDITED = _LONG.replace("Last winter.", "Last spring rain.")
_MOVED = "# Ink\n\nInk is scarce.\n\n## Since\n\nLast winter.\n\n## Why\n\nThe mill burned."
_SECTIONS: dict[str | None, dict[str, str]] = {
    None: {},
    _SHORT: {"Ink": "Ink is scarce."},
    _LONG: {"Ink": "Ink is scarce.", "Why": "The mill burned.", "Since": "Last winter."},
    _EDITED: {"Ink": "Ink is scarce.", "Why": "The mill burned.", "Since": "Last spring rain."},
    _MOVED: {"Ink": "Ink is scarce.", "Since": "Last winter.", "Why": "The mill burned."},
}
"""Every section text has a length of its own, so the fake's vector names the text it was made
from, and a vector reused for the wrong section is seen."""
_FILES = ("decisions/a.md", "decisions/b.md")
type _State = tuple[str | None, str | None]
_PAIRS: tuple[tuple[_State, ...], ...] = tuple(
    itertools.product(itertools.product(_SECTIONS, (None, _SHORT)), repeat=2)
)
_TRIPLES: tuple[tuple[_State, ...], ...] = tuple(
    tuple((text, None) for text in texts) for texts in itertools.product(_SECTIONS, repeat=3)
)


@pytest.mark.parametrize("histories", [_PAIRS, _TRIPLES], ids=["two-files", "three-versions"])
def test_the_git_index_mirrors_git_after_any_change_and_any_failed_write(
    tmp_path: Path, *, histories: tuple[tuple[_State, ...], ...]
) -> None:
    """Rule: once a run finishes, the index holds each declared file's current sections and nothing
    else, whatever was added, edited, moved, renamed, deleted or put back, and wherever an earlier
    run broke off. Every write of every run but the last is made to fail once.

    Rule: each section's vector is the embedding of its own text, and Gemini embeds only sections
    whose text no row of the same file held before the run, as the ask to embed only changed
    sections says."""
    repository, commits = Repository(tmp_path), dict[_State, str]()
    for state in dict.fromkeys(itertools.chain.from_iterable(histories)):
        commits[state] = repository.commit(dict(zip(_FILES, state, strict=True)))
    checked = 0
    for history in histories:
        for broken_run in range(len(history)):
            for broken_write in itertools.count(1):
                namespace, broke = MemoryService(), False
                for run, state in enumerate(history):
                    _ = repository.git("update-ref", "refs/heads/main", commits[state])
                    git_rows = namespace.namespace(f"{LIBRARY_NAMESPACE}.git.{PROJECT.name}")
                    if run == broken_run:
                        git_rows.failing_writes.add(git_rows.writes + broken_write)
                    done = index_git(_target(namespace), repository.home, max_usd=Decimal("0.10"))
                    broke = broke or isinstance(done, Failure)
                    git_rows.failing_writes.clear()
                if not broke:
                    break
                held = _texts_by_file(namespace)
                gemini = FakeGemini()
                target = _target(namespace, gemini)
                _ = index_git(target, repository.home, max_usd=Decimal("0.10")).unwrap()
                case = (history, broken_run, broken_write)
                assert _held_sections(namespace) == sorted(
                    (path, heading, body)
                    for path, text in zip(_FILES, history[-1], strict=True)
                    for heading, body in _SECTIONS[text].items()
                ), case
                for row in namespace.rows().values():
                    assert row["vector"] == gemini.vector(str(row["content"]), dims=4), case
                unheld = Counter(
                    text
                    for parent, texts in _texts_by_file(namespace).items()
                    for text in texts - held.get(parent, set())
                )
                assert Counter(gemini.embedded) <= unheld, case
                checked += 1
    assert checked > 600


def _texts_by_file(namespace: MemoryService) -> dict[str, set[str]]:
    """The section texts each file's rows hold, by the file's id."""
    found: dict[str, set[str]] = {}
    for row in namespace.rows().values():
        found.setdefault(str(row["parent"]), set()).add(str(row["content"]))
    return found


def _held_sections(namespace: MemoryService) -> list[tuple[str, str, str]]:
    """A list, so a section the index holds twice is seen."""
    return sorted(
        (str(row["path"]), str(row["heading"]), str(row["content"]).rsplit("\n\n", 1)[-1])
        for row in namespace.rows().values()
    )
