"""Captures: the approved moments of a screenshot or a recording, searchable beside notes.

A library has no captures until its host turns them on with `Library(extra=(CAPTURES,))`. Each
record is one approved moment, never every frame, keyed `<capture>/<moment>`. Its `data` holds what
was seen and said in a typed form, and the save writes its searchable text from that data, so the
text can never say something the data does not. What people said, typed or noted comes first, and
what a model wrote comes after, under headings that name it as the model's.
"""

import json
import re
from collections.abc import Iterator, Sequence
from typing import Annotated, ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from returns.result import Failure, Result, Success

from minerva.collections import Collection, Data
from minerva.store_records import RecordInput

CAPTURE = "capture"
CAPTURE_TAG = "capture:"

_ID = r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?"
CaptureId = Annotated[str, StringConstraints(pattern=rf"^{_ID}$")]
"""A capture's or a moment's own name, which never changes: lowercase letters, digits and
hyphens, up to 64 characters."""
MarkId = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?$")
]
MediaRef = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,30}:[A-Za-z0-9._-][A-Za-z0-9._/-]{0,199}$"),
]
"""`<scheme>:<path>`, such as `lucid:rec-7f3a/rev-2/at-17000`, which the place that serves the
media resolves after checking access. It cannot carry a host, a query, user details, escapes or a
web scheme, where signed links keep their tokens: no `//` after the scheme, `?`, `=`, `&`, `%`, `@`,
spaces, or `http:` and the like. A bare secret in the path is not detected, so never put one there."""
_REFUSED_SCHEMES = frozenset({"http", "https", "ftp", "file", "data", "blob", "s3", "r2"})
Millis = Annotated[int, Field(ge=0, le=100 * 3600 * 1000)]
"""Milliseconds of the recording's own clock."""
Text = Annotated[str, StringConstraints(min_length=1, max_length=20_000)]
Name = Annotated[str, StringConstraints(min_length=1, max_length=200)]
Fraction = Annotated[float, Field(ge=0, le=1)]

_UNDERLINE = re.compile(r"[=-]+")
"""A line that turns the line above it into a Markdown heading."""
_EDGE = 1e-9
"""How far past the picture's edge a box may reach, for sums such as 0.1 + 0.9 that floats round up."""


class _Model(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)


class Box(_Model):
    """A rectangle as fractions of the picture's width and height, from its top left corner."""

    x: Fraction
    y: Fraction
    width: Fraction
    height: Fraction

    @model_validator(mode="after")
    def _inside(self) -> Self:
        if self.x + self.width > 1 + _EDGE or self.y + self.height > 1 + _EDGE:
            raise ValueError("a box stays inside the picture")
        return self


class Span(_Model):
    start_ms: Millis
    end_ms: Millis

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end_ms < self.start_ms:
            raise ValueError("a span ends at or after it starts")
        return self


class Line(Span):
    """What someone said, word for word."""

    text: Text
    speaker: Name | None = None


class SeenText(_Model):
    """Text shown on screen, and where."""

    text: Text
    box: Box | None = None


class HumanNote(_Model):
    text: Text
    author: Name | None = None


MarkKind = Literal["arrow", "box", "circle", "ink", "highlight", "step", "text", "mask"]


class Mark(_Model):
    """A mark drawn on the picture, by its id in the capture's own marks."""

    id: MarkId
    kind: MarkKind
    box: Box
    span: Span | None = None


class Highlight(_Model):
    text: Text
    span: Span | None = None


class ModelText(_Model):
    """What a model wrote about the moment, kept apart from what people said and saw."""

    descriptions: tuple[Text, ...] = ()
    summaries: tuple[Text, ...] = ()
    highlights: tuple[Highlight, ...] = ()

    @property
    def empty(self) -> bool:
        return not (self.descriptions or self.summaries or self.highlights)


class Provenance(_Model):
    """Which model made the moment's machine text, and by which route: `a` for the owner's own API
    endpoint, `b` for a subscription run on their own computer."""

    model: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")]
    route: Literal["a", "b"]


class CaptureMoment(_Model):
    capture: CaptureId
    moment: CaptureId
    source: Literal["recording", "screenshot"]
    """A camera-only clip is a recording."""
    revision: Annotated[int, Field(ge=0)]
    """The capture's revision the moment was approved on, 0 while it has no edits."""
    span: Span | None = None
    """When the moment plays. A recording needs one and a screenshot has none."""
    media: MediaRef
    speech: tuple[Line, ...] = ()
    visible_text: tuple[SeenText, ...] = ()
    notes: tuple[HumanNote, ...] = ()
    marks: tuple[Mark, ...] = ()
    machine: ModelText = ModelText()
    provenance: Provenance | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        problem = next(_problems(self), None)
        if problem is not None:
            raise ValueError(problem)
        return self

    @property
    def key(self) -> str:
        return f"{self.capture}/{self.moment}"


def _problems(moment: CaptureMoment) -> Iterator[str]:
    checks = (_timing, _speech_order, _marks_once, _provenance, _media)
    return (problem for problem in (check(moment) for check in checks) if problem is not None)


def _timing(moment: CaptureMoment) -> str | None:
    if moment.source == "recording" and moment.span is None:
        return "a recording's moment needs its span"
    if moment.source == "screenshot" and (moment.span is not None or moment.speech):
        return "a screenshot's moment has no span and no speech"
    return None


def _speech_order(moment: CaptureMoment) -> str | None:
    starts = [line.start_ms for line in moment.speech]
    return None if starts == sorted(starts) else "speech is in the order it was said"


def _marks_once(moment: CaptureMoment) -> str | None:
    ids = [mark.id for mark in moment.marks]
    return None if len(set(ids)) == len(ids) else "each mark id appears once"


def _provenance(moment: CaptureMoment) -> str | None:
    machine_made = moment.speech or moment.visible_text or not moment.machine.empty
    if machine_made and moment.provenance is None:
        return "speech, visible text and model text need their provenance"
    return None


def _media(moment: CaptureMoment) -> str | None:
    if moment.media.split(":", 1)[0] in _REFUSED_SCHEMES:
        return "media is an opaque reference, never a URL"
    return None


def capture_text(moment: CaptureMoment) -> str:
    """The searchable text: time-coded speech, visible text and notes, then the model's text under
    headings that name the model and route."""
    made = moment.provenance
    by = "" if made is None else f" ({made.model}, route {made.route.upper()})"
    notes = [f"{note.author}: {note.text}" if note.author else note.text for note in moment.notes]
    highlights = [_timed(item.span, item.text) for item in moment.machine.highlights]
    sections = (
        *_section("Speech", [_line(line) for line in moment.speech]),
        *_section("Visible text", [seen.text for seen in moment.visible_text]),
        *_section("Notes", notes),
        *_section(f"AI descriptions{by}", moment.machine.descriptions),
        *_section(f"AI summaries{by}", moment.machine.summaries),
        *_section(f"AI highlights{by}", highlights),
    )
    return "\n\n".join(sections)


def _section(heading: str, lines: Sequence[str]) -> Iterator[str]:
    if lines:
        yield f"## {heading}\n\n" + "\n".join(_one_line(line) for line in lines)


def _one_line(text: str) -> str:
    """Each item on one line that opens no heading of its own, such as one that passes it off as a
    model's: a `#` in front, or a run of `=` or `-` that would make the line above it a heading,
    gets a `\\` in front."""
    flat = " ".join(text.split())
    return f"\\{flat}" if flat.startswith("#") or _UNDERLINE.fullmatch(flat) else flat


def _line(line: Line) -> str:
    said = f"{line.speaker}: {line.text}" if line.speaker else line.text
    return _timed(line, said)


def _timed(span: Span | None, text: str) -> str:
    return text if span is None else f"[{_clock(span.start_ms)}-{_clock(span.end_ms)}] {text}"


def _clock(ms: int) -> str:
    """`mm:ss.mmm`, with hours in front from the first hour."""
    hours, rest = divmod(ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    seconds, millis = divmod(rest, 1000)
    clock = f"{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{hours}:{clock}" if hours else clock


def _write_text(value: RecordInput, data: Data) -> Result[str, str]:
    if value.url is not None:
        return Failure("A capture has no url. Its media is the opaque reference in `data.media`.")
    text = capture_text(CaptureMoment.model_validate_json(json.dumps(data)))
    if value.text not in ("", text):
        return Failure("A capture's text is written from its data. Send it empty.")
    return Success(text)


def _key_fits(value: RecordInput, data: Data) -> bool:
    return value.key == f"{data['capture']}/{data['moment']}"


def _refuse_tags(tags: Sequence[str], data: Data) -> str | None:
    wrong = [tag for tag in tags if tag.startswith(CAPTURE_TAG) and tag != _tag(data)]
    return f"The tag {wrong[0]} names another capture." if wrong else None


def _derive_tags(_value: RecordInput, data: Data) -> tuple[tuple[str, ...], list[str]]:
    return (CAPTURE_TAG,), [_tag(data)]


def _tag(data: Data) -> str:
    return f"{CAPTURE_TAG}{data['capture']}"


CAPTURES = Collection(
    name=CAPTURE,
    key_pattern=rf"^{_ID}/{_ID}$",
    description="One approved moment of a screenshot or recording, such as a Lucid capture",
    model=CaptureMoment,
    needs_workspace=True,
    tags=(f"{CAPTURE_TAG}<capture>",),
    rules=(
        "The key is `<data.capture>/<data.moment>`; both stay the same for the moment's life.",
        "Send `text` empty: the save writes it from `data`, time-coded speech, visible text and "
        + "notes first, then the model's descriptions, summaries and highlights under headings "
        + "naming `data.provenance`.",
        "Times are milliseconds of the recording. Boxes are fractions of the picture.",
        "`data.media` is an opaque reference, never a URL or token, and a capture has no `url`.",
        "Save approved moments only, not every frame.",
        "A save writes the `capture:` tag.",
    ),
    key_fits=_key_fits,
    refuse_tags=_refuse_tags,
    derive_tags=_derive_tags,
    write_text=_write_text,
)
"""The capture collection, off until a host adds it to `Library.extra`."""
