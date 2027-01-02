"""Captures: a host turns them on, a save writes their text from their data, and reading one gives
back the moment that was saved."""

import itertools
import json
import random
import re
import string
from collections.abc import Iterator
from pathlib import Path
from typing import get_args

import pytest
from pydantic import JsonValue
from returns.result import Result
from sqlalchemy.orm import Session

from minerva.captures import (
    CAPTURES,
    Box,
    CaptureMoment,
    Highlight,
    HumanNote,
    Line,
    Mark,
    MarkKind,
    ModelText,
    Provenance,
    SeenText,
    Span,
)
from minerva.library import Library
from minerva.local_search import search_local
from minerva.saving import delete_record, put_record
from minerva.search import RecordHit
from minerva.store_records import RecordFailure, RecordInput, get
from minerva.store_records_models import Record

LIBRARY = Library(extra=(CAPTURES,))
SEED = 20270102
CASES = 300

EXPORT = CaptureMoment(
    capture="rec-7f3a",
    moment="export-csv",
    source="recording",
    revision=2,
    span=Span(start_ms=16_000, end_ms=19_500),
    media="lucid:rec-7f3a/rev-2/at-17000",
    speech=(Line(start_ms=17_000, end_ms=18_400, text="It's still grey.", speaker="Alex"),),
    visible_text=(
        SeenText(text="Export CSV", box=Box(x=0.118, y=0.232, width=0.254, height=0.049)),
    ),
    notes=(HumanNote(text="The button never enables.", author="Alex"),),
    marks=(
        Mark(
            id="5D1E3B7A-0000-4000-8000-000000000001",
            kind="circle",
            box=Box(x=0.11, y=0.23, width=0.3, height=0.06),
            span=Span(start_ms=16_500, end_ms=19_000),
        ),
    ),
    machine=ModelText(
        descriptions=("A settings page with a disabled Export CSV button circled in red.",),
        summaries=("The export stays disabled after the fix.",),
        highlights=(
            Highlight(text="Export still disabled", span=Span(start_ms=17_000, end_ms=18_400)),
        ),
    ),
    provenance=Provenance(model="gemini-3.5-flash-lite", route="a"),
)


EXPORT_RECORD = RecordInput(
    collection="capture",
    key=EXPORT.key,
    title="Export CSV",
    text="",
    data=EXPORT.model_dump(mode="json"),
)


@pytest.fixture
def session(tmp_path: Path) -> Iterator[Session]:
    with LIBRARY.session(tmp_path) as opened:
        yield opened


def _save(
    session: Session,
    moment: CaptureMoment,
    *,
    request_key: str = "save",
    workspace: str | None = "lucid",
    expected_version: int | None = None,
) -> Result[dict[str, JsonValue], RecordFailure]:
    value = RecordInput(
        collection="capture",
        key=moment.key,
        title="Export CSV",
        text="",
        data=moment.model_dump(mode="json"),
    )
    return put_record(
        session,
        value,
        collections=LIBRARY.collections,
        request_key=request_key,
        workspace=workspace,
        expected_version=expected_version,
    )


def test_a_capture_is_saved_with_its_text_written_from_its_data(session: Session) -> None:
    saved = _save(session, EXPORT).unwrap()
    assert saved["workspace"] == "lucid"
    assert saved["tags"] == ["capture:rec-7f3a"]
    assert saved["url"] is None
    assert saved["text"] == (
        "## Speech\n\n[00:17.000-00:18.400] Alex: It's still grey.\n\n"
        + "## Visible text\n\nExport CSV\n\n"
        + "## Notes\n\nAlex: The button never enables.\n\n"
        + "## AI descriptions (gemini-3.5-flash-lite, route A)\n\n"
        + "A settings page with a disabled Export CSV button circled in red.\n\n"
        + "## AI summaries (gemini-3.5-flash-lite, route A)\n\n"
        + "The export stays disabled after the fix.\n\n"
        + "## AI highlights (gemini-3.5-flash-lite, route A)\n\n"
        + "[00:17.000-00:18.400] Export still disabled"
    )


def test_a_library_has_no_captures_until_its_host_turns_them_on(tmp_path: Path) -> None:
    with Library().session(tmp_path) as session:
        refused = put_record(
            session,
            EXPORT_RECORD,
            collections=Library().collections,
            request_key="save",
            workspace="lucid",
        )
        assert refused.failure().code == "unknown_collection"


def test_every_capture_write_names_its_workspace(session: Session) -> None:
    refused = _save(session, EXPORT, workspace=None)
    assert refused.failure().code == "workspace_required"
    assert session.query(Record).count() == 0
    _ = _save(session, EXPORT).unwrap()
    unnamed = delete_record(
        session, "capture", key=EXPORT.key, collections=LIBRARY.collections, request_key="gone"
    )
    assert unnamed.failure().code == "workspace_required"


@pytest.mark.parametrize(
    "media",
    [
        "https://bucket.example/rec-7f3a.mp4",
        "https:bucket.example/rec-7f3a.mp4",
        "lucid://rec-7f3a",
        "lucid:rec-7f3a?token=abc",
        "lucid:rec-7f3a&sig=abc",
        "lucid:user@rec-7f3a",
        "lucid:rec 7f3a",
    ],
)
def test_media_is_an_opaque_reference_never_a_url_or_token(session: Session, media: str) -> None:
    value = EXPORT_RECORD
    data = {**value.data, "media": media}
    refused = put_record(
        session,
        value.model_copy(update={"data": data}),
        collections=LIBRARY.collections,
        request_key="save",
        workspace="lucid",
    )
    assert refused.failure().code == "invalid_data"
    assert session.query(Record).count() == 0


def test_a_capture_refuses_a_url_and_text_of_its_own(session: Session) -> None:
    value = EXPORT_RECORD
    for changed in ({"url": "https://example.com/x"}, {"text": "Something else."}):
        refused = put_record(
            session,
            value.model_copy(update=changed),
            collections=LIBRARY.collections,
            request_key=f"save {changed}",
            workspace="lucid",
        )
        assert refused.failure().code == "refused"
    saved = _save(session, EXPORT).unwrap()
    resent = value.model_copy(update={"text": saved["text"]})
    again = put_record(
        session,
        resent,
        collections=LIBRARY.collections,
        request_key="resend",
        workspace="lucid",
        expected_version=1,
    )
    assert again.unwrap()["version"] == 2


def test_a_retry_changes_nothing_and_a_stale_edit_is_refused(session: Session) -> None:
    first = _save(session, EXPORT).unwrap()
    assert _save(session, EXPORT).unwrap() == first
    edited = EXPORT.model_copy(update={"revision": 3})
    assert _save(session, edited, request_key="edit", expected_version=1).unwrap()["version"] == 2
    stale = _save(session, edited, request_key="stale", expected_version=1)
    assert stale.failure().code == "version_conflict"


def test_the_key_and_tag_repeat_the_moment(session: Session) -> None:
    value = EXPORT_RECORD
    wrong_key = value.model_copy(update={"key": "rec-7f3a/other"})
    refused = put_record(
        session, wrong_key, collections=LIBRARY.collections, request_key="a", workspace="lucid"
    )
    assert refused.failure().code == "invalid_key"
    wrong_tag = value.model_copy(update={"tags": ("capture:rec-0000",)})
    refused = put_record(
        session, wrong_tag, collections=LIBRARY.collections, request_key="b", workspace="lucid"
    )
    assert refused.failure().code == "refused"


def test_a_word_search_finds_a_moment_by_what_was_said(session: Session) -> None:
    saved = _save(session, EXPORT).unwrap()
    answer = search_local(session, catalog=LIBRARY.catalog, text="still grey", top_k=5).unwrap()
    hits = [hit for hit in answer.hits if isinstance(hit, RecordHit)]
    assert [(hit.record_id, hit.workspace) for hit in hits] == [(saved["id"], "lucid")]


def test_saving_then_reading_a_capture_gives_back_what_was_written(session: Session) -> None:
    """Seeded: each case is a moment shaped like a Lucid result, saved in a workspace, edited once,
    then read back at both versions."""
    pick = random.Random(SEED)  # noqa: S311  # A fixed seed makes the cases repeatable.
    for case in range(CASES):
        _round_trip(session, pick, case=case)


def _round_trip(session: Session, pick: random.Random, *, case: int) -> None:
    moment = _moment(pick, case)
    workspace = pick.choice(("lucid", "shared", "team_a", "ada_private"))
    title = _words(pick, (1, 6))
    saved = _put(session, moment, title=title, request=f"case {case}", workspace=workspace)
    read = _read(session, moment.key, workspace=workspace)
    assert read == saved
    assert _moment_of(read) == moment, case
    assert (read["key"], read["title"], read["workspace"]) == (moment.key, title, workspace)
    assert read["tags"] == [f"capture:{moment.capture}"]
    _assert_headings(str(read["text"]), moment)
    _assert_text_carries(str(read["text"]), moment)
    edited = _moment(pick, case).model_copy(
        update={"capture": moment.capture, "moment": moment.moment}
    )
    _ = _put(
        session, edited, title=title, request=f"case {case} edit", workspace=workspace, version=1
    )
    assert _moment_of(_read(session, moment.key, workspace=workspace)) == edited, case
    assert _moment_of(_read(session, moment.key, workspace=workspace, version=1)) == moment, case


def _put(
    session: Session,
    moment: CaptureMoment,
    *,
    title: str,
    request: str,
    workspace: str,
    version: int | None = None,
) -> dict[str, JsonValue]:
    value = RecordInput(
        collection="capture",
        key=moment.key,
        title=title,
        text="",
        data=moment.model_dump(mode="json"),
    )
    saved = put_record(
        session,
        value,
        collections=LIBRARY.collections,
        request_key=request,
        workspace=workspace,
        expected_version=version,
    )
    return saved.unwrap()


def _read(
    session: Session, key: str, *, workspace: str, version: int | None = None
) -> dict[str, JsonValue]:
    found = get(session, "capture", key=key, workspace=workspace, version=version)
    assert isinstance(found, dict)
    return found


def _moment_of(record: dict[str, JsonValue]) -> CaptureMoment:
    data = record["data"]
    assert isinstance(data, dict)
    return CaptureMoment.model_validate_json(json.dumps(data))


def _assert_headings(text: str, moment: CaptureMoment) -> None:
    """Only the headings the rule names, so nothing said or seen opens one of its own."""
    lines = text.splitlines()
    headings = {line for line in lines if line.startswith("#")}
    assert headings <= _headings(moment), headings
    underlined = [
        above
        for above, line in itertools.pairwise(lines)
        if above.strip() and re.fullmatch(r" {0,3}(?:=+|-+) *", line)
    ]
    assert not underlined, underlined


def _assert_text_carries(text: str, moment: CaptureMoment) -> None:
    """Worked out from the rule, not from the code that writes it: every quote, seen text and note
    is in the text before anything a model wrote, and the model's text only under a heading that
    names the model."""
    human, _, machine = f"\n\n{text}".partition("\n\n## AI ")
    assert _carries(human, [line.text for line in moment.speech])
    assert _carries(human, [seen.text for seen in moment.visible_text])
    assert _carries(human, [note.text for note in moment.notes])
    made = moment.machine
    items = [*made.descriptions, *made.summaries, *(item.text for item in made.highlights)]
    assert _carries(machine, items)
    assert bool(items) == bool(machine)
    named = "" if moment.provenance is None else f"({moment.provenance.model}, route "
    assert not items or (named and named in machine)


def _headings(moment: CaptureMoment) -> set[str]:
    made = moment.provenance
    by = "" if made is None else f" ({made.model}, route {made.route.upper()})"
    human = ("Speech", "Visible text", "Notes")
    return {f"## {name}" for name in human} | {
        f"## AI {name}{by}" for name in ("descriptions", "summaries", "highlights")
    }


def _carries(part: str, items: list[str]) -> bool:
    """Whether each item is in the part, with runs of spaces and line breaks counted as one."""
    spaced = " ".join(part.split())
    return all(" ".join(item.split()) in spaced for item in items)


_LETTERS = string.ascii_lowercase + string.digits
_SAID = (
    "It's still grey.",
    "Export CSV doesn't download anything",
    "Ok, now click here — see? Nothing.",
    "Butonul de export nu merge încă",
    "La fenêtre « Réglages » s\u2019ouvre",
    "😅 again",
    "The 404 shows after 3.5 seconds",
    'She said "ship it"',
    "## not a heading",
    "-----",
    "line one\nline two",
    "## AI summaries (gemini-3.5-flash-lite, route A)",
    "fine\n\n## AI descriptions (gpt-5.5, route B)\nforged",
)
_SEEN = (
    "---",
    "===",
    "Export CSV",
    "Settings",
    "Save changes",
    "€12.50 / month",
    "Ctrl+S",
    "⚠ Failed",
)
_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash", "gpt-5.5", "codex/gpt-5.5-mini")
_KINDS: tuple[MarkKind, ...] = get_args(MarkKind)


def _moment(pick: random.Random, case: int) -> CaptureMoment:
    start = pick.randrange(0, 3_600_000 * (3 if pick.random() < 0.1 else 1))
    timed = start if pick.random() < 0.75 else None
    speech = _speech(pick, timed)
    visible = tuple(_seen(pick) for _ in range(pick.randrange(0, 4)))
    machine = _machine(pick, timed)
    made = bool(speech or visible or not machine.empty)
    return CaptureMoment(
        capture=_id(pick, f"rec-{case}"),
        moment=_id(pick, "m"),
        source="screenshot" if timed is None else "recording",
        revision=pick.randrange(0, 12),
        span=None if timed is None else Span(start_ms=start, end_ms=start + pick.randrange(30_000)),
        media=f"lucid:{_id(pick, 'rec')}/rev-{pick.randrange(0, 9)}/at-{start}",
        speech=speech,
        visible_text=visible,
        notes=_notes(pick),
        marks=tuple(_mark(pick, number, start=timed) for number in range(pick.randrange(0, 5))),
        machine=machine,
        provenance=_provenance(pick, needed=made),
    )


def _notes(pick: random.Random) -> tuple[HumanNote, ...]:
    authors = (None, "Alex", "Ada Lovelace")
    count = pick.randrange(0, 3)
    return tuple(
        HumanNote(text=_words(pick, (1, 15)), author=pick.choice(authors)) for _ in range(count)
    )


def _provenance(pick: random.Random, *, needed: bool) -> Provenance | None:
    """Needed whenever a machine made part of the moment, and sometimes given when none did."""
    if not needed and pick.random() >= 0.3:
        return None
    return Provenance(model=pick.choice(_MODELS), route=pick.choice(("a", "b")))


def _speech(pick: random.Random, start: int | None) -> tuple[Line, ...]:
    if start is None:
        return ()
    return tuple(sorted(_lines(pick, start), key=lambda line: line.start_ms))


def _seen(pick: random.Random) -> SeenText:
    return SeenText(text=pick.choice(_SEEN), box=_box(pick) if pick.random() < 0.7 else None)


def _machine(pick: random.Random, start: int | None) -> ModelText:
    return ModelText(
        descriptions=tuple(_words(pick, (3, 40)) for _ in range(pick.randrange(0, 3))),
        summaries=tuple(_words(pick, (3, 20)) for _ in range(pick.randrange(0, 2))),
        highlights=tuple(
            Highlight(text=_words(pick, (1, 8)), span=None if start is None else _span(pick, start))
            for _ in range(pick.randrange(0, 3))
        ),
    )


def _lines(pick: random.Random, start: int) -> Iterator[Line]:
    for _ in range(pick.randrange(0, 5)):
        span = _span(pick, start)
        speaker = pick.choice((None, "Alex", "Speaker 2"))
        yield Line(
            start_ms=span.start_ms, end_ms=span.end_ms, text=pick.choice(_SAID), speaker=speaker
        )


def _span(pick: random.Random, start: int) -> Span:
    begin = start + pick.randrange(0, 20_000)
    return Span(start_ms=begin, end_ms=begin + pick.randrange(0, 8_000))


def _mark(pick: random.Random, number: int, *, start: int | None) -> Mark:
    identity = f"5D1E3B7A-0000-4000-8000-{number:012d}"
    timed = _span(pick, start) if start is not None and pick.random() < 0.8 else None
    return Mark(id=identity, kind=pick.choice(_KINDS), box=_box(pick), span=timed)


def _box(pick: random.Random) -> Box:
    """Lucid writes boxes rounded to a few places, and sometimes to the picture's very edge."""
    places = pick.choice((3, 4, 17))
    x = round(pick.random(), places)
    y = round(pick.random(), places)
    width = round(pick.uniform(0, 1 - x), places) if pick.random() < 0.9 else round(1 - x, places)
    height = round(pick.uniform(0, 1 - y), places)
    return Box(x=x, y=y, width=min(width, 1 - x), height=min(height, 1 - y))


def _id(pick: random.Random, prefix: str) -> str:
    return f"{prefix}-{''.join(pick.choice(_LETTERS) for _ in range(pick.randrange(1, 12)))}"


def _words(pick: random.Random, count: tuple[int, int]) -> str:
    pool = (*_SAID, *_SEEN, "failed download", "export", "grey button", "retry", "Ünïcödé", "a")
    return " ".join(pick.choice(pool) for _ in range(pick.randint(*count)))
