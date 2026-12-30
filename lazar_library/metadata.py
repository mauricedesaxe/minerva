"""What a note says about itself: its project, kind, status and effective date.

One home per item. A host names the kinds its notes have. Decisions, specs and stories live in
their project's Git files, which the library only points to, so a note can never claim one of
those kinds.
"""

import re
from collections.abc import Sequence
from datetime import date
from enum import StrEnum
from typing import Annotated, ClassVar, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
    create_model,
    model_validator,
)

from lazar_library.store_data import StoredData
from lazar_library.store_records import RecordInput


class GitKind(StrEnum):
    DECISION = "decision"
    SPEC = "spec"
    STORY = "story"


class Status(StrEnum):
    DRAFT = "draft"
    ACCEPTED = "accepted"
    SUPERSEDED = "superseded"
    RETIRED = "retired"


PROJECT_PATTERN = r"^[a-z0-9]+(?:[.-][a-z0-9]+)*$"
Project = Annotated[str, StringConstraints(pattern=PROJECT_PATTERN, max_length=60)]
_PROJECT = TypeAdapter[str](Project)

PROJECT_TAG = "project:"
KIND_TAG = "kind:"
STATUS_TAG = "status:"

_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_DATE_KEY = re.compile(r"\d{4}-\d{2}-\d{2}")


KIND_PATTERN = r"^[a-z][a-z0-9_]*$"
Kind = Annotated[str, StringConstraints(pattern=KIND_PATTERN, max_length=40)]


class NoteKinds(BaseModel):
    """The kinds a host's notes have. A note's key is `<kind>:<name>`."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    names: Annotated[tuple[Kind, ...], Field(min_length=1)]
    dated: frozenset[Kind] = frozenset()
    """Kinds with one note a day, whose key ends in that day: `<kind>:2026-01-31`."""
    also_under: dict[Kind, Kind] = Field(default_factory=dict)
    """The other kind whose keys a kind may keep. A key never changes, so a note whose kind was
    corrected still starts with the first one."""
    hidden: frozenset[Kind] = frozenset()
    """Kinds a search leaves out unless it asks for them."""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if len(set(self.names)) != len(self.names):
            raise ValueError("a note kind is named twice")
        taken = sorted(set(self.names) & {str(kind) for kind in GitKind})
        if taken:
            raise ValueError(f"{', '.join(taken)} name Git files, not notes")
        used = self.dated | self.hidden | self.also_under.keys() | set(self.also_under.values())
        unknown = sorted(used - set(self.names))
        if unknown:
            raise ValueError(f"{', '.join(unknown)} not among the note kinds")
        return self

    @property
    def key_pattern(self) -> str:
        return rf"^({'|'.join(self.names)}):.+$"

    def key_fits(self, value: RecordInput, data: dict[str, JsonValue]) -> bool:
        """The key's prefix names the note's kind, and a dated note is keyed by its day."""
        prefix, _, name = value.key.partition(":")
        kind = data.get("kind")
        if prefix not in self.names or not isinstance(kind, str):
            return False
        if kind != prefix and self.also_under.get(kind) != prefix:
            return False
        if prefix in self.dated:
            return _is_day(name)
        return _SLUG.fullmatch(name) is not None


NOTE_KINDS = NoteKinds(
    names=("research", "feedback", "idea", "progress_log"), hidden=frozenset({"progress_log"})
)
"""What a host that names no kinds of its own gets."""


class NoteRecord(StoredData):
    kind: Kind
    project: Project | None = None
    status: Status | None = None
    effective_on: date | None = Field(
        default=None,
        description="The day the content holds from, when it is not the day it occurred or was saved.",
    )
    original_created_at: AwareDatetime | None = None
    original_updated_at: AwareDatetime | None = None


def note_model(kinds: NoteKinds) -> type[NoteRecord]:
    """`NoteRecord` narrowed to a host's kinds, so its JSON schema lists them."""

    def known(value: str) -> str:
        if value in {str(kind) for kind in GitKind}:
            raise ValueError(
                f"a {value} lives in its project's Git files and search returns a pointer to it; "
                + "store the evidence behind it as a note"
            )
        if value not in kinds.names:
            raise ValueError(f"a note's kind is one of {', '.join(kinds.names)}")
        return value

    listed = WithJsonSchema({"type": "string", "enum": [*kinds.names]})
    return create_model(
        "NoteRecord",
        __base__=NoteRecord,
        kind=(Annotated[Kind, AfterValidator(known), listed], ...),
    )


def _is_day(text: str) -> bool:
    if _DATE_KEY.fullmatch(text) is None:
        return False
    try:
        _ = date.fromisoformat(text)
    except ValueError:
        return False
    return True


def note_tags(_: RecordInput, data: dict[str, JsonValue]) -> tuple[tuple[str, ...], list[str]]:
    """The tag prefixes the typed fields own, and their tags. A field left empty owns nothing, so
    a note saved with only a `project:` tag stays findable by project."""
    fields = ((KIND_TAG, "kind"), (PROJECT_TAG, "project"), (STATUS_TAG, "status"))
    owned = [(prefix, data[name]) for prefix, name in fields if data.get(name) is not None]
    return tuple(prefix for prefix, _ in owned), [f"{prefix}{value}" for prefix, value in owned]


def tag_refusal(tags: Sequence[str], data: dict[str, JsonValue]) -> str | None:
    """Why a note's own tags are refused: search trusts these tags, so each must mean what the
    typed field would."""
    if data.get("status") is None and any(tag.startswith(STATUS_TAG) for tag in tags):
        return "Set a note's status in data.status, not with a status: tag."
    if data.get("project") is not None:
        return None
    named = {tag.removeprefix(PROJECT_TAG) for tag in tags if tag.startswith(PROJECT_TAG)}
    if len(named) > 1:
        return "A note has one project: set it in data.project, not with several project tags."
    for name in named:
        try:
            _ = _PROJECT.validate_python(name)
        except ValidationError:
            return (
                f"{PROJECT_TAG + name!r} is not a project tag: use lowercase words joined by "
                + "hyphens, 60 characters at most."
            )
    return None
