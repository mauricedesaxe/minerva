"""Pure-Python record domain models, receipt digests, and workspace/effective-day helpers.

Shared by the local SQLAlchemy store (`store_records.py`, `saving.py`) and the Cloudflare D1
adapter (`d1_store.py`, `d1_words.py`) with zero dependency on SQLAlchemy, `greenlet`, `fcntl`, or
threads.
"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Annotated, ClassVar

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
)

from minerva.word_tokens import record_content
from minerva.workspaces import SHARED, WORKSPACE, WORKSPACE_PATTERN


class RecordInput(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    collection: Annotated[str, Field(min_length=1)]
    key: Annotated[str, Field(min_length=1)]
    title: str
    text: str
    data: dict[str, JsonValue]
    tags: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = ()
    url: str | None = None
    author: str | None = None
    occurred_at: AwareDatetime | None = None
    own: bool = False


class RecordFailure(BaseModel):
    code: str
    message: str


class RecordRef(BaseModel):
    """What a receipt or a saved search keeps in place of a copy of the record."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    id: int
    version: int
    tags: Annotated[list[str] | None, Field(exclude_if=lambda tags: tags is None)] = None
    """The tags that write saved, only where a host later changed them without a new version."""


@dataclass(frozen=True)
class InWorkspaces:
    """A key asked for without a workspace that two or more workspaces hold."""

    workspaces: tuple[str, ...]

    @property
    def failure(self) -> RecordFailure:
        named = ", ".join(self.workspaces)
        return RecordFailure(
            code="ambiguous", message=f"The workspaces {named} each hold this key. Name one."
        )


LOCAL = "local"
"""The caller of a save made on the store's own computer, by its command or a program."""

REFERENCE_KEY = "$record"

CANONICAL_JSON = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
"""One spelling per value, because hashes of this text decide whether a retried write matches."""


def content_sha(value: RecordInput) -> str:
    """SHA-256 hex digest of a record's searchable title + text content."""
    content = record_content(value.title, value.text)
    return hashlib.sha256(content.encode()).hexdigest()


def receipt_digest(args: Mapping[str, object], *, workspace: str) -> str:
    """A save to the shared workspace hashes as it did before workspaces, so a retry of a save made
    then still matches its receipt."""
    named = dict(args) if workspace == SHARED else {**args, "workspace": workspace}
    return hashlib.sha256(CANONICAL_JSON.encode(named).encode()).hexdigest()


def workspace_problem(*names: str) -> RecordFailure | None:
    """Why a name cannot be a workspace, for every write that names one: it becomes part of a
    TurboPuffer namespace's name, which a later index or search would fail to build."""
    for name in names:
        try:
            _ = WORKSPACE.validate_python(name)
        except ValidationError:
            message = f"A workspace name matches {WORKSPACE_PATTERN}, in at most 40 characters."
            return RecordFailure(code="invalid_workspace", message=message)
    return None


def reference(ref: RecordRef) -> dict[str, object]:
    """How a saved answer names a record, for `hydrate` to fill in when it is read."""
    return {REFERENCE_KEY: ref.model_dump()}


class ListPosition(str):
    """Where a page of `list_records` ended: its last key, and the workspace of its last record
    when the page ended inside that key's records in several workspaces. It is the key itself as
    a string, as a page's end was before workspaces, so a caller that passes it back as `after`
    resumes where it ended, and a plain key as `after` starts after every record of that key. The
    workspace travels beside the key, never inside it, as any string can be a host's key."""

    workspace: str | None

    def __new__(cls, key: str, workspace: str | None = None) -> "ListPosition":
        position = super().__new__(cls, key)
        position.workspace = workspace
        return position


def next_fields(following: ListPosition | None) -> dict[str, str | None]:
    """How the command and the server name where a page ended, for the caller to pass back as
    `after` and `after_workspace`."""
    if following is None:
        return {"next": None, "next_workspace": None}
    return {"next": str(following), "next_workspace": following.workspace}


def effective_at(data_json: str, *, occurred_at: str | None, created_at: str) -> datetime:
    """In UTC, so its date is the record's effective day."""
    parsed: object = json.loads(data_json)
    day = parsed.get("effective_on") if isinstance(parsed, dict) else None
    if isinstance(day, str):
        return datetime.combine(date.fromisoformat(day), time.min, tzinfo=UTC)
    moment = datetime.fromisoformat(occurred_at or created_at)
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
