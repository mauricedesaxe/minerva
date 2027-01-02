"""What a search may be narrowed by, said once for the index and once for a local record.

The index can hold an older version of a record than the store, so every hit is checked again
against the current one with `accepts`, which must agree with `index_filter`. Workspaces are not in
`index_filter`: a search asks only their namespaces, and `accepts` checks each record's workspace
again, so a record moved since it was indexed is never found in its old one.
"""

from __future__ import annotations

from collections.abc import Collection as Group
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from turbopuffer.types.custom import Filter

from minerva.metadata import (
    KIND_TAG,
    PROJECT_TAG,
    STATUS_TAG,
    Kind,
    NoteKinds,
    Project,
    Status,
)
from minerva.workspaces import Workspace


class SearchFilters(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    collection: str | None = Field(default=None, min_length=1)
    tag: str | None = Field(default=None, min_length=1, max_length=200)
    project: Project | None = None
    kind: Kind | None = None
    status: Status | None = None
    author: str | None = Field(default=None, min_length=1)
    own: bool | None = None
    since: date | None = None
    until: date | None = None
    workspaces: tuple[Workspace, ...] | None = Field(default=None, min_length=1)
    """Only records in these. None for every workspace."""


@dataclass(frozen=True)
class Scope:
    """The filters a search asked for, and the tags left out of one that does not ask for them by
    `kind`, `status` or `tag`."""

    filters: SearchFilters
    hidden: tuple[str, ...]

    @property
    def author(self) -> str | None:
        """As the index holds it, so `AdaExample` and `@adaexample` find the same rows."""
        asked = self.filters.author
        return None if asked is None else asked.casefold().removeprefix("@")

    @property
    def required(self) -> tuple[str, ...]:
        asked = self.filters
        named = (
            asked.tag,
            None if asked.project is None else f"{PROJECT_TAG}{asked.project}",
            None if asked.kind is None else f"{KIND_TAG}{asked.kind}",
            None if asked.status is None else f"{STATUS_TAG}{asked.status}",
        )
        return tuple(tag for tag in named if tag is not None)

    @property
    def excluded(self) -> tuple[str, ...]:
        return tuple(tag for tag in self.hidden if tag not in self.required)


def scope(filters: SearchFilters, kinds: NoteKinds) -> Scope:
    hidden = (f"{KIND_TAG}{name}" for name in kinds.names if name in kinds.hidden)
    return Scope(filters, (*hidden, f"{STATUS_TAG}{Status.SUPERSEDED}"))


def index_filter(wanted: Scope) -> Filter:
    value = wanted.filters
    clauses: list[Filter] = [("tags", "Contains", tag) for tag in wanted.required]
    clauses.extend(("Not", ("tags", "Contains", tag)) for tag in wanted.excluded)
    if value.collection is not None:
        clauses.append(("collection", "Eq", value.collection))
    if wanted.author is not None:
        clauses.append(("author", "Eq", wanted.author))
    if value.own is not None:
        clauses.append(("own", "Eq", value.own))
    if value.since is not None:
        clauses.append(("published_at", "Gte", value.since.isoformat()))
    if value.until is not None:
        clauses.append(("published_at", "Lt", value.until.isoformat()))
    return ("And", clauses)


def accepts(
    wanted: Scope,
    *,
    workspace: str | None,
    collection: str,
    tags: Group[str],
    day: date,
    author: str = "",
    own: bool = False,
) -> bool:
    """`workspace` is a record's. A Git file has none, and its project decides whether it is read."""
    value = wanted.filters
    return (
        (workspace is None or value.workspaces is None or workspace in value.workspaces)
        and (value.collection is None or value.collection == collection)
        and all(tag in tags for tag in wanted.required)
        and not any(tag in tags for tag in wanted.excluded)
        and wanted.author in (None, author.casefold().removeprefix("@"))
        and (value.own is None or value.own == own)
        and (value.since is None or day >= value.since)
        and (value.until is None or day < value.until)
    )
