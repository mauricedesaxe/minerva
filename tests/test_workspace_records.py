"""The workspaces plan: a key is unique inside a workspace, a record moves between workspaces with
its history, and reading a key two workspaces hold asks which one."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import JsonValue
from returns.result import Failure, Success
from sqlalchemy.orm import Session

from lazar_library.library import Library
from lazar_library.saving import put_record
from lazar_library.store import open_session
from lazar_library.store_moves import move
from lazar_library.store_records import (
    InWorkspaces,
    ListPosition,
    RecordInput,
    get,
    list_records,
    put,
    versions,
)
from lazar_library.workspaces import SHARED

LIBRARY = Library()
TEA = RecordInput(
    collection="note",
    key="idea:mint-tea",
    title="Mint tea",
    text="Offer mint tea after dinner.",
    data={"kind": "idea"},
)


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


def _put(session: Session, note: RecordInput, *, request_key: str, workspace: str) -> int:
    saved = put_record(
        session,
        note,
        collections=LIBRARY.collections,
        request_key=request_key,
        workspace=workspace,
    )
    assert isinstance(saved, Success), saved
    version = saved.unwrap()["version"]
    assert isinstance(version, int)
    return version


def test_two_workspaces_keep_their_own_record_under_one_key(session: Session) -> None:
    assert _put(session, TEA, request_key="shared tea", workspace=SHARED) == 1
    garden = TEA.model_copy(update={"text": "Grow mint by the wall."})
    assert _put(session, garden, request_key="garden tea", workspace="garden") == 1

    held = get(session, "note", key=TEA.key, workspace="garden")
    assert held is not None
    assert (held["text"], held["workspace"]) == ("Grow mint by the wall.", "garden")
    asked = get(session, "note", key=TEA.key)
    assert isinstance(asked, InWorkspaces)
    assert asked.workspaces == ("garden", SHARED)
    assert asked.failure.code == "ambiguous"
    assert isinstance(versions(session, "note", key=TEA.key), InWorkspaces)


def test_a_bad_workspace_name_is_refused(session: Session) -> None:
    for name in ("Garden", "tea-room", "tea.room", "_tea", "tea__room", "", "a" * 41):
        saved = put_record(
            session, TEA, collections=LIBRARY.collections, request_key=name, workspace=name
        )
        assert isinstance(saved, Failure), name
        assert saved.failure().code == "invalid_workspace", name


def test_a_key_that_reads_like_a_list_position_still_pages_as_a_key(session: Session) -> None:
    """A host may have saved any string as a key before workspaces, even one written like a key
    and a workspace in JSON. Beside a key held in two workspaces, each record still comes once."""
    for number, (key, workspace) in enumerate(
        (('["a","garden"]', SHARED), ("a", "garden"), ("a", SHARED), ("b", SHARED))
    ):
        note = TEA.model_copy(update={"key": key})
        assert isinstance(put(session, note, request_key=str(number), workspace=workspace), Success)
    listed: list[tuple[JsonValue, JsonValue]] = []
    after: str | None = None
    for _page in range(6):
        page, after = list_records(session, "note", limit=1, after=after)
        listed.extend((row["key"], row["workspace"]) for row in page)
        if after is None:
            break
    assert listed == [('["a","garden"]', SHARED), ("a", "garden"), ("a", SHARED), ("b", SHARED)]
    rest, _ = list_records(session, "note", after='["a","garden"]', limit=1)
    assert [row["key"] for row in rest] == ["a"]


def test_a_list_page_keeps_its_limit_and_resumes_inside_one_key(session: Session) -> None:
    """The limit holds when one key is in several workspaces, the next page starts at the next
    workspace of that key, and a key alone, as a page before workspaces ended, still starts after
    every record of it."""
    for key in ("a", "b", "c"):
        note = TEA.model_copy(update={"key": f"idea:{key}"})
        for workspace in (SHARED, "garden"):
            _ = _put(session, note, request_key=f"{key} {workspace}", workspace=workspace)
    pages: list[list[tuple[JsonValue, JsonValue]]] = []
    after: str | None = None
    while True:
        page, after = list_records(session, "note", limit=1 if not pages else 3, after=after)
        pages.append([(row["key"], row["workspace"]) for row in page])
        if after is None:
            break
    assert pages == [
        [("idea:a", "garden")],
        [("idea:a", SHARED), ("idea:b", "garden"), ("idea:b", SHARED)],
        [("idea:c", "garden"), ("idea:c", SHARED)],
    ]
    rest, end = list_records(session, "note", after="idea:b", limit=3)
    assert [(row["key"], row["workspace"]) for row in rest] == [
        ("idea:c", "garden"),
        ("idea:c", SHARED),
    ]
    assert end is None
    backwards, _ = list_records(
        session, "note", after=ListPosition("idea:b", "garden"), limit=3, descending=True
    )
    assert [(row["key"], row["workspace"]) for row in backwards] == [
        ("idea:b", SHARED),
        ("idea:a", "garden"),
        ("idea:a", SHARED),
    ]
    only, _ = list_records(session, "note", workspace="garden")
    assert [row["key"] for row in only] == ["idea:a", "idea:b", "idea:c"]


def test_a_store_write_refuses_a_name_no_namespace_can_take(session: Session) -> None:
    """The store's own `put` and `move`, under the command and the server, refuse it too."""
    _ = _put(session, TEA, request_key="tea", workspace=SHARED)
    stored = put(session, TEA, request_key="bad", workspace="Tea-Room")
    assert isinstance(stored, Failure)
    assert stored.failure().code == "invalid_workspace"
    moved = move(
        session, "note", key=TEA.key, source=SHARED, target="tea room", request_key="bad move"
    )
    assert isinstance(moved, Failure)
    assert moved.failure().code == "invalid_workspace"


def test_a_moved_record_keeps_its_history_and_a_repeat_changes_nothing(session: Session) -> None:
    _ = _put(session, TEA, request_key="first", workspace=SHARED)
    edited = TEA.model_copy(update={"text": "Offer mint tea all day."})
    _ = _put(session, edited, request_key="second", workspace=SHARED)
    before = get(session, "note", key=TEA.key, workspace=SHARED)
    assert before is not None

    moved = move(
        session, "note", key=TEA.key, source=SHARED, target="garden", request_key="to garden"
    )
    assert isinstance(moved, Success), moved
    again = move(
        session, "note", key=TEA.key, source=SHARED, target="garden", request_key="to garden"
    )
    assert again.unwrap() == moved.unwrap()

    after = get(session, "note", key=TEA.key, workspace="garden")
    assert after is not None
    unchanged = ("id", "version", "text", "updated_at", "saved_by")
    assert {name: after[name] for name in unchanged} == {name: before[name] for name in unchanged}
    assert after["workspace"] == "garden"
    assert get(session, "note", key=TEA.key, workspace=SHARED) is None
    first = get(session, "note", key=TEA.key, version=1, workspace="garden")
    assert first is not None
    assert (first["text"], first["workspace"]) == (TEA.text, "garden")
    assert versions(session, "note", key=TEA.key, workspace="garden") == ([2, 1], None)


@pytest.mark.parametrize(
    ("source", "target", "code"),
    [
        (SHARED, SHARED, "invalid_move"),
        ("tea_room", SHARED, "missing"),
        (SHARED, "garden", "taken"),
    ],
)
def test_a_move_that_cannot_happen_is_refused(
    session: Session, *, source: str, target: str, code: str
) -> None:
    _ = _put(session, TEA, request_key="shared", workspace=SHARED)
    _ = _put(session, TEA, request_key="garden", workspace="garden")
    refused = move(session, "note", key=TEA.key, source=source, target=target, request_key="move")
    assert isinstance(refused, Failure)
    assert refused.failure().code == code
