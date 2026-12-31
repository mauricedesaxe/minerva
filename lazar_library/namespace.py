"""The TurboPuffer namespaces the content index lives in, and the attribute schema their rows carry.

Each workspace has a namespace of its own, and so does each declared Git project, all named from
the library's namespace. A search asks only the namespaces of what it may read, so a namespace is
where one workspace's rows end and another's begin.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import ValidationError
from turbopuffer.types.attribute_schema_param import AttributeSchemaParam
from turbopuffer.types.custom import Filter
from turbopuffer.types.distance_metric import DistanceMetric
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.namespace_multi_query_response import NamespaceMultiQueryResponse
from turbopuffer.types.namespace_summary import NamespaceSummary
from turbopuffer.types.namespace_write_response import NamespaceWriteResponse

from lazar_library.workspaces import WORKSPACE, WORKSPACE_PATTERN


class ContentNamespace(Protocol):
    """The slice of `turbopuffer.Namespace` the library uses."""

    def write(
        self,
        *,
        deletes: list[str] = ...,
        delete_by_filter: Filter = ...,
        distance_metric: DistanceMetric = ...,
        schema: dict[str, AttributeSchemaParam] = ...,
        extra_body: dict[str, object] | None = ...,
    ) -> NamespaceWriteResponse: ...

    def multi_query(self, *, queries: Iterable[Query]) -> NamespaceMultiQueryResponse: ...

    def delete_all(self) -> object: ...


class NamespaceService(Protocol):
    """The slice of `turbopuffer.Turbopuffer` the library uses."""

    def namespace(self, namespace: str) -> ContentNamespace: ...

    def namespaces(self, *, prefix: str) -> Iterable[NamespaceSummary]:
        """Every page of them: the client's pager fetches the next as it is read."""
        ...


CHILD_NAME = r"[A-Za-z0-9_-]+"
"""How a workspace or a Git project appears in a namespace's name: with no dot, so the last dot of
the name always comes before it."""

_CHILD = re.compile(rf"(?s:.+)\.(?:workspace|git)\.{CHILD_NAME}")
"""How each namespace of a library is named, from any library's name."""

_KEPT = re.compile(r"[A-Za-z0-9-]")
_SPELLED = re.compile(r"(?:[A-Za-z0-9-]|_[0-9a-f]{2})+")


def spelled(project: str) -> str:
    """A Git project's name as its namespace spells it: every byte but a letter, a digit or `-`
    becomes `_` and two hex digits, so `release.docs` is `release_2edocs`. Any name a project had
    before workspaces keeps its rows, while the whole namespace name stays within TurboPuffer's 128
    characters (`Namespaces.too_long`), and no two names meet."""
    return "".join(
        char if _KEPT.fullmatch(char) else "".join(f"_{byte:02x}" for byte in char.encode())
        for char in project
    )


def _unspelled(name: str) -> str | None:
    """The project a namespace spells, or None when no project's name is spelled this way."""
    if _SPELLED.fullmatch(name) is None:
        return None
    parts = re.findall(r"_([0-9a-f]{2})|(.)", name)
    data = b"".join(bytes.fromhex(byte) if byte else char.encode() for byte, char in parts)
    try:
        project = data.decode()
    except UnicodeDecodeError:
        return None
    return project if spelled(project) == name else None


Kind = Literal["workspace", "git"]


@dataclass(frozen=True)
class Namespaces:
    """Every namespace of one library: `<library>.workspace.<workspace>` and
    `<library>.git.<project>`. Neither a workspace's name nor a project's as spelled holds a dot, so
    a name says which library, which kind and which child it belongs to, and no two libraries'
    names meet."""

    service: NamespaceService
    library: str

    def child(self, kind: Kind, name: str) -> ContentNamespace:
        """The namespace of one workspace, or of one Git project by its name as the host gives it.
        TurboPuffer takes letters, digits, `-`, `_` and `.` in a name, up to 128 of them. The whole
        name is checked here, before any request, as a long library name can make it too long."""
        full = self._name(kind, name)
        if re.fullmatch(r"[A-Za-z0-9._-]{1,128}", full) is None:
            raise ValueError(f"{full!r} cannot name a TurboPuffer namespace")
        return self.service.namespace(full)

    def too_long(self, children: Iterable[tuple[Kind, str]]) -> str | None:
        """Why the namespaces of these children cannot all be made, when one name would pass
        TurboPuffer's limit, so a run can stop before it changes anything."""
        over = sorted(
            {full for kind, name in children if len(full := self._name(kind, name)) > 128}
        )
        if not over:
            return None
        return (
            f"TurboPuffer takes namespace names of up to 128 characters, and {', '.join(over)} "
            + "would be longer. Shorten the library's namespace (LAZAR_LIBRARY_NAMESPACE, or "
            + "Library.namespace), or the workspace or Git project named in it"
        )

    def _name(self, kind: Kind, name: str) -> str:
        if kind == "workspace":
            try:
                spelling = WORKSPACE.validate_python(name)
            except ValidationError as error:
                raise ValueError(f"{name!r} is not a workspace name") from error
        else:
            spelling = spelled(name)
        return f"{self.library}.{kind}.{spelling}"

    def children(self, kind: Kind) -> list[str]:
        """Every workspace or Git project with a namespace, whether or not the store or the host
        knows of it, as after a restore from before the workspace was made. A longer library name
        that starts with this one's leaves a dot in what follows the prefix, which no child's name
        holds, so its namespaces never count here."""
        start = f"{self.library}.{kind}."
        names = [item.id.removeprefix(start) for item in self.service.namespaces(prefix=start)]
        if kind == "workspace":
            return sorted(name for name in names if re.fullmatch(WORKSPACE_PATTERN, name))
        return sorted(project for name in names if (project := _unspelled(name)) is not None)

    @property
    def before_workspaces(self) -> ContentNamespace | None:
        """The one namespace a library used for every row before workspaces, or None when its name
        is also how another library names a workspace's or a Git project's namespace: then whose
        it is cannot be told, and it is neither copied from nor deleted."""
        if _CHILD.fullmatch(self.library) is not None:
            return None
        return self.service.namespace(self.library)


NAMESPACE_SCHEMA: dict[str, AttributeSchemaParam] = {
    "content": {
        "type": "string",
        "full_text_search": {"language": "english", "stemming": True},
    },
    "source": {"type": "string"},
    "kind": {"type": "string"},
    "author": {"type": "string"},
    "own": {"type": "bool"},
    "published_at": {"type": "datetime"},
    "parent": {"type": "string"},
    "chunk": {"type": "uint"},
}
"""`published_at` is a TurboPuffer `datetime`, which the pinned client lists as a valid attribute
type, so `since` and `until` filter inside the index. Rows carry it as RFC 3339 text. `parent`
and `chunk` are set on the rows of chunk 1 and up of a split document, and absent on a document's
own row, so a search can tell the two apart."""

STORE_SCHEMA: dict[str, AttributeSchemaParam] = {
    **NAMESPACE_SCHEMA,
    "collection": {"type": "string", "filterable": True},
    "tags": {"type": "[]string", "filterable": True},
    **{
        name: {"type": "string", "filterable": False}
        for name in (
            "home",
            "repo",
            "path",
            "title",
            "heading",
            "git_sha",
            "blob",
            "section_sha",
            "embedding_model",
        )
    },
}
"""The store's namespace: records, and pointers to Git files, which alone carry the last group.
A Git row's `embedding_model` says which model made its vector, because the index is the only
place that vector is kept."""
