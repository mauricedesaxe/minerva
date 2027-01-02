"""The library plan: notes say their project, kind and status in checked fields, a receipt names a
record's version instead of copying it, and a host names the kinds its own notes have. The project
knowledge checklist: a host can require project, status and date on every note, from a registered
list of projects."""

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import BaseModel, JsonValue, TypeAdapter, ValidationError
from returns.result import Failure, Result
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.library import Library
from lazar_library.local_search import search_local
from lazar_library.metadata import NOTE_FIELDS, NoteFields, NoteKinds
from lazar_library.saving import delete_record, put_record
from lazar_library.search import Answer, SearchFailure
from lazar_library.store import open_session
from lazar_library.store_records import RecordInput, get
from lazar_library.store_records_models import StoreRequest
from tests.host import LIBRARY, REMINDER
from tests.served import TEA, Json, serving, token_for

TEXT = "Three visitors asked to download the menu."


class _Property(BaseModel):
    enum: list[str] = []


class _NoteSchema(BaseModel):
    properties: dict[str, _Property]


_KIND = TypeAdapter(_NoteSchema)


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


def _note(key: str, *tags: str, text: str = TEXT, **labels: JsonValue) -> RecordInput:
    data = {"kind": key.partition(":")[0], **labels}
    return RecordInput(collection="note", key=key, title="Menu", text=text, data=data, tags=tags)


def test_a_notes_fields_become_the_tags_search_filters_by(session: Session) -> None:
    value = _note("feedback:menu", project="teapot", status="accepted")
    saved = put_record(session, value, collections=LIBRARY.collections, request_key="save").unwrap()
    assert saved["tags"] == ["kind:feedback", "project:teapot", "status:accepted"]


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (_note("research:choice", kind="decision"), "Git files"),
        (_note("research:choice", status="final"), "status"),
        (_note("research:choice", project="Tea Pot"), "project"),
        (_note("research:choice", "status:accepted"), "data.status"),
        (_note("research:choice", "project:Tea Pot"), "project tag"),
        (_note("research:choice", f"project:{'a' * 61}"), "project tag"),
        (_note("research:choice", "project:teapot", "project:lighthouse"), "one project"),
        (_note("idea:choice", kind="feedback"), "identity"),
    ],
    ids=[
        "git-kind",
        "status",
        "project",
        "status-tag",
        "project-tag",
        "long-tag",
        "two-tags",
        "key",
    ],
)
def test_a_note_with_a_wrong_label_is_refused(
    session: Session, *, value: RecordInput, reason: str
) -> None:
    refused = put_record(session, value, collections=LIBRARY.collections, request_key="save")
    assert isinstance(refused, Failure)
    assert reason in refused.failure().message
    assert get(session, "note", key=value.key) is None


def test_a_receipt_names_the_version_and_still_replays_the_saved_record(session: Session) -> None:
    first = _note("feedback:menu")
    saved = put_record(
        session, first, collections=LIBRARY.collections, request_key="first"
    ).unwrap()
    edited = _note("feedback:menu", text="They now want it printed.")
    _ = put_record(session, edited, collections=LIBRARY.collections, request_key="second").unwrap()
    receipt = session.get(StoreRequest, ("local", "first"))
    assert receipt is not None
    assert json.loads(receipt.outcome) == {"id": saved["id"], "version": 1}
    assert (
        put_record(session, first, collections=LIBRARY.collections, request_key="first").unwrap()
        == saved
    )


LAB = Library(
    kinds=NoteKinds(
        names=("experiment", "observation", "calibration"),
        dated=frozenset({"calibration"}),
        also_under={"observation": "experiment"},
        hidden=frozenset({"calibration"}),
    )
)
"""A host whose notes are a laboratory's."""


def _kept(session: Session, *, key: str, kind: str) -> bool:
    saved = put_record(
        session, _note(key, kind=kind), collections=LAB.collections, request_key=f"{key} {kind}"
    )
    return not isinstance(saved, Failure)


def test_a_host_names_the_kinds_its_notes_have(session: Session) -> None:
    """The library plan: hosts register note kinds."""
    assert _kept(session, key="experiment:steep-time", kind="experiment")
    assert _kept(session, key="experiment:leaf-size", kind="observation")
    assert not _kept(session, key="observation:leaf-size", kind="experiment")
    assert not _kept(session, key="idea:new-pot", kind="idea")
    assert _kept(session, key="calibration:2026-01-31", kind="calibration")
    assert not _kept(session, key="calibration:2026-02-31", kind="calibration")
    assert not _kept(session, key="calibration:scale", kind="calibration")
    notes = next(item for item in LAB.collections if item.name == "note")
    assert _KIND.validate_python(notes.model.model_json_schema()).properties["kind"].enum == [
        "experiment",
        "observation",
        "calibration",
    ]


@pytest.mark.parametrize(
    "kinds",
    [
        {"names": ("decision",)},
        {"names": ("idea", "idea")},
        {"names": ("idea",), "hidden": frozenset({"log"})},
        {"names": ("Big Idea",)},
        {"names": ()},
    ],
    ids=["git-kind", "twice", "unknown-hidden", "spelling", "none"],
)
def test_note_kinds_that_could_not_work_are_refused(kinds: dict[str, object]) -> None:
    """A note of a Git file's kind would hold settled text in two places."""
    with pytest.raises(ValidationError):
        _ = NoteKinds.model_validate(kinds)


def test_a_guarded_collection_needs_the_version_a_write_replaces(session: Session) -> None:
    guarded = Library(extra=(replace(REMINDER, guarded=True),)).collections
    value = RecordInput(
        collection="reminder", key="kettle", title="Kettle", text="", data={"status": "open"}
    )
    refused = put_record(session, value, collections=guarded, request_key="blind")
    assert refused.failure().code == "guarded"
    saved = put_record(session, value, collections=guarded, request_key="new", expected_version=0)
    assert saved.unwrap()["version"] == 1
    blind = delete_record(
        session, "reminder", key="kettle", collections=guarded, request_key="blind delete"
    )
    assert blind.failure().code == "guarded"
    gone = delete_record(
        session,
        "reminder",
        key="kettle",
        collections=guarded,
        request_key="gone",
        expected_version=1,
    )
    assert gone.unwrap()["version"] == 2


TEAHOUSE = Library(
    note_fields=NoteFields(projects=("teapot", "shared"), required=frozenset(NOTE_FIELDS))
)
"""A host that follows the project knowledge checklist: every note names a registered project, a
status and the day it holds from."""


class _Tool(BaseModel):
    name: str
    description: str


class _Tools(BaseModel):
    tools: list[_Tool]


class _Listed(BaseModel):
    result: _Tools


def test_a_served_host_names_the_fields_it_requires_and_refuses_a_note_without_them(
    tmp_path: Path,
) -> None:
    """Agents save over MCP, so they read what a note needs from the save tool and are refused
    there too."""
    with serving(tmp_path, library=TEAHOUSE) as caller:
        token = token_for(tmp_path, "ada")
        refused = caller.call(token, "save", arguments=TEA | {"request_key": "bare"}).error
        assert refused.startswith("invalid_data:")
        assert all(f"{name}\n  Field required" in refused for name in NOTE_FIELDS)
        data: Json = {
            "kind": "idea",
            "project": "teapot",
            "status": "draft",
            "effective_on": "2026-12-30",
        }
        whole: Json = {**TEA, "data": data, "request_key": "whole"}
        assert caller.call(token, "save", arguments=whole).body["tags"] == [
            "kind:idea",
            "project:teapot",
            "status:draft",
        ]
        _, text = caller.post("tools/list", {}, headers={"Authorization": f"Bearer {token}"})
        [save] = [
            tool for tool in _Listed.model_validate_json(text).result.tools if tool.name == "save"
        ]
        assert '"required":["kind","project","status","effective_on"]' in save.description
        assert '"project":{"enum":["teapot","shared"]' in save.description


def test_a_search_knows_a_registered_project_before_any_note_names_it(session: Session) -> None:
    def searched(project: str) -> Result[Answer, SearchFailure]:
        return search_local(
            session,
            catalog=TEAHOUSE.catalog,
            text="menu",
            top_k=5,
            filters=SearchFilters(project=project),
        )

    assert searched("teapot").unwrap().hits == ()
    assert searched("lighthouse").failure().code == "unknown_project"


def test_a_project_registered_twice_is_refused() -> None:
    with pytest.raises(ValidationError):
        _ = NoteFields(projects=("teapot", "teapot"))
