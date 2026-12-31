"""The project knowledge checklist's rule for a host's notes, checked over every case up to a
stated bound on the real code: every note names its project, status and date, and the project
comes from a registered list."""

import itertools
from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import JsonValue
from returns.result import Failure, Result
from sqlalchemy.orm import Session

from lazar_library.library import Library
from lazar_library.metadata import NOTE_FIELDS, NoteField, NoteFields
from lazar_library.saving import put_record
from lazar_library.store import open_session
from lazar_library.store_records import RecordFailure, RecordInput, get

_SENT: tuple[tuple[dict[str, JsonValue], ...], ...] = (
    ({}, {"project": None}, {"project": "teapot"}, {"project": "lighthouse"}),
    ({}, {"status": None}, {"status": "accepted"}),
    ({}, {"effective_on": None}, {"effective_on": "2026-11-02"}),
)
"""Each field left out, sent as null, or set; a project registered or not."""
_REGISTRIES = (None, ("teapot", "shared"))
_PROJECT_TAGS = (None, "teapot", "lighthouse")
_REQUIRED = tuple(
    frozenset(chosen)
    for size in range(len(NOTE_FIELDS) + 1)
    for chosen in itertools.combinations(NOTE_FIELDS, size)
)


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with open_session(tmp_path) as store:
        yield store.session


def _kept(
    required: frozenset[NoteField],
    registry: tuple[str, ...] | None,
    *,
    present: dict[str, JsonValue],
    tag: str | None,
) -> bool:
    """The rule's own words: every required field holds a value, and the project named in data,
    else in a tag, is registered when the host registered any."""
    named = present.get("project", tag)
    return required <= present.keys() and (registry is None or named is None or named in registry)


def _check(
    session: Session,
    saved: Result[dict[str, JsonValue], RecordFailure],
    *,
    key: str,
    present: dict[str, JsonValue],
    kept: bool,
    case: object,
) -> None:
    assert isinstance(saved, Failure) != kept, case
    if not kept:
        assert get(session, "note", key=key) is None, case
        return
    stored = saved.unwrap()["data"]
    assert isinstance(stored, dict), case
    assert {name: stored[name] for name in NOTE_FIELDS} == {
        name: present.get(name) for name in NOTE_FIELDS
    }, case


def test_a_note_is_kept_only_with_every_required_field_and_a_registered_project(
    session: Session,
) -> None:
    """Rule, from the project knowledge checklist: whichever of project, status and effective date
    a host requires, and whether it registered its projects, a note save is refused exactly when
    one required field is missing or the project it names, in `data.project` or else in a
    `project:` tag, is not registered. Every other save is kept with those fields."""
    hosts = {
        (required, registry): Library(
            note_fields=NoteFields(projects=registry, required=required)
        ).collections
        for required, registry in itertools.product(_REQUIRED, _REGISTRIES)
    }
    cases = list(itertools.product(hosts, itertools.product(*_SENT), _PROJECT_TAGS))
    for number, ((required, registry), parts, tag) in enumerate(cases):
        sent: dict[str, JsonValue] = {name: item for part in parts for name, item in part.items()}
        value = RecordInput(
            collection="note",
            key=f"research:case-{number}",
            title="Pricing",
            text="pricing",
            data={"kind": "research", **sent},
            tags=() if tag is None else (f"project:{tag}",),
        )
        collections = hosts[required, registry]
        saved = put_record(session, value, collections=collections, request_key=value.key)
        present: dict[str, JsonValue] = {k: v for k, v in sent.items() if v is not None}
        kept = _kept(required, registry, present=present, tag=tag)
        case = (sorted(required), registry, sent, tag)
        _check(session, saved, key=value.key, present=present, kept=kept, case=case)
    assert len(cases) == 8 * 2 * 4 * 3 * 3 * 3
