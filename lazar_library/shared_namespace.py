"""Move an index from before workspaces, which kept every row in the library's own namespace."""

from collections.abc import Collection as Group
from collections.abc import Sequence
from functools import partial

from returns.result import Failure, Result, Success
from turbopuffer import NotFoundError, TurbopufferError
from turbopuffer.types.custom import Filter
from turbopuffer.types.namespace_multi_query_params import Query
from turbopuffer.types.row import Row

from lazar_library.gemini import ProviderFailure
from lazar_library.git_index import GIT_COLLECTION, GIT_ID, LISTING_PAGE, upsert_rows, written
from lazar_library.namespace import ContentNamespace, Namespaces


def copy_shared_git_rows(
    namespaces: Namespaces, projects: Group[str]
) -> Result[int, ProviderFailure]:
    """Copy the Git rows of `projects` from the one namespace a library used before workspaces to
    their own, with the vectors they hold, so nothing is embedded again. The namespace stays: it
    goes only once a whole run has finished (`retire_shared_namespace`), so a run that breaks off
    copies again. Only projects about to be indexed in the same run are copied, so the index mends
    any file Git has changed since, from the vectors copied, at no Gemini cost. Its records are
    never copied: the store keeps their vectors and sends them to their workspaces.

    A file is copied only into where every row the project's own namespace holds of it is one of
    the old rows, as a copy that broke off leaves it: then the rows it lacks are copied, its first
    row, which vouches for the file, last. A file whose first row is there is finished, and one
    holding a row of its own was indexed since, finished or broken off: an old row put beside it
    would undo a shortened edit or vouch for a file the index has not finished. The number of Git
    rows copied."""
    before = namespaces.before_workspaces
    copied = 0
    after: str | None = None
    carried: list[dict[str, object]] = []
    while projects and before is not None:
        page = _whole_rows(before, after=after)
        if isinstance(page, Failure):
            return page
        rows = page.unwrap()
        ending = len(rows) < LISTING_PAGE
        files = _files(carried + [_copyable(row) for row in rows], projects)
        # A full page may end partway through a file, whose rest comes on the next page.
        carried = files.pop(_parent(rows[-1]), []) if rows and not ending else []
        sent = _copy_files(namespaces, files)
        if isinstance(sent, Failure):
            return sent
        copied += sent.unwrap()
        if ending:
            break
        after = str(rows[-1].id)
    return Success(copied)


def _copyable(row: Row) -> dict[str, object]:
    attributes = dict(row.model_extra or {})
    attributes.pop("$dist", None)
    return {"id": row.id, "vector": row.vector, **attributes}


def _parent(row: Row) -> str:
    return str((row.model_extra or {}).get("parent"))


def _files(
    rows: list[dict[str, object]], projects: Group[str]
) -> dict[str, list[dict[str, object]]]:
    """The rows of `projects` by the file they belong to, in id order."""
    files: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        if str(row.get("repo")) in projects:
            files.setdefault(str(row.get("parent")), []).append(row)
    return files


def _copy_files(
    namespaces: Namespaces, files: dict[str, list[dict[str, object]]]
) -> Result[int, ProviderFailure]:
    by_project: dict[str, dict[str, list[dict[str, object]]]] = {}
    for parent, held in files.items():
        by_project.setdefault(str(held[0].get("repo")), {})[parent] = held
    copied = 0
    for project, parents in sorted(by_project.items()):
        destination = namespaces.child("git", project)
        present = _present_rows(destination, sorted(parents))
        if isinstance(present, Failure):
            return present
        missing = [
            row
            for parent, rows in parents.items()
            for row in _missing(rows, held=present.unwrap().get(parent, set()))
        ]
        rest = [row for row in missing if row.get("chunk") != 0]
        first = [row for row in missing if row.get("chunk") == 0]
        for part in (rest, first):
            sent = upsert_rows(destination, part) if part else Success(None)
            if isinstance(sent, Failure):
                return sent
        copied += len(rest) + len(first)
    return Success(copied)


def retire_shared_namespace(namespaces: Namespaces) -> Result[None, ProviderFailure]:
    """Delete the namespace from before workspaces, once a run of every workspace and project has
    sent every record and Git file to its own."""
    before = namespaces.before_workspaces
    return Success(None) if before is None else written(lambda: _delete_namespace(before))


def drop_undeclared_projects(
    namespaces: Namespaces, declared: Group[str]
) -> Result[int, ProviderFailure]:
    """Delete the namespace of each Git project the library no longer declares, as the index did
    with their rows when one namespace held them all. A namespace is taken for this library's only
    when it holds nothing but Git rows, as a namespace someone made by hand under that name may
    hold anything. The number deleted."""
    try:
        listed = namespaces.children("git")
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer listing failed: {error}", retryable=True))
    dropped = 0
    for project in sorted(set(listed) - set(declared)):
        namespace = namespaces.child("git", project)
        try:
            if not _holds_only_git_rows(namespace):
                continue
        except NotFoundError:
            continue
        except TurbopufferError as error:
            return Failure(ProviderFailure(f"TurboPuffer query failed: {error}", retryable=True))
        gone = written(partial(_delete_namespace, namespace))
        if isinstance(gone, Failure):
            return gone
        dropped += 1
    return Success(dropped)


def _holds_only_git_rows(namespace: ContentNamespace) -> bool:
    """No row sorts before the Git rows' ids, and none after them: `;` follows `:`."""
    queries: list[Query] = [
        {"rank_by": ("id", "asc"), "top_k": 1, "filters": ("id", "Lt", GIT_ID)},
        {"rank_by": ("id", "asc"), "top_k": 1, "filters": ("id", "Gte", "git;")},
    ]
    response = namespace.multi_query(queries=queries)
    return not any(result.rows for result in response.results)


def _whole_rows(
    namespace: ContentNamespace, *, after: str | None
) -> Result[Sequence[Row], ProviderFailure]:
    """Git rows with every attribute and their vector. A namespace with no Git row has never
    declared their attributes, and TurboPuffer refuses a filter on one, so it is listed first."""
    wanted: list[Filter] = [("collection", "Eq", GIT_COLLECTION)]
    if after is not None:
        wanted.append(("id", "Gt", after))
    query: Query = {
        "rank_by": ("id", "asc"),
        "top_k": LISTING_PAGE,
        "filters": ("And", wanted),
        "include_attributes": True,
    }
    try:
        if after is None and not _holds_git_rows(namespace):
            return Success([])
        response = namespace.multi_query(queries=[query])
    except NotFoundError:
        return Success([])
    except TurbopufferError as error:
        return Failure(ProviderFailure(f"TurboPuffer query failed: {error}", retryable=True))
    if len(response.results) != 1:
        return Failure(
            ProviderFailure("TurboPuffer returned an unexpected result count.", retryable=False)
        )
    return Success(response.results[0].rows or [])


_Kept = tuple[str, str, str]
"""What tells one Git row from another version of it: its id, its file's blob, its section's SHA."""


def _kept(row: dict[str, object]) -> _Kept:
    return (str(row.get("id")), str(row.get("blob")), str(row.get("section_sha")))


def _missing(rows: list[dict[str, object]], *, held: set[_Kept]) -> list[dict[str, object]]:
    """The old rows of one file still to copy, given those the destination holds of it."""
    old = {_kept(row) for row in rows}
    first = next((_kept(row) for row in rows if row.get("chunk") == 0), None)
    if first is None or first in held or not held <= old:
        return []
    return [row for row in rows if _kept(row) not in held]


def _present_rows(
    namespace: ContentNamespace, parents: list[str]
) -> Result[dict[str, set[_Kept]], ProviderFailure]:
    """The rows the namespace holds of each of these files."""
    found: dict[str, set[_Kept]] = {}
    after: str | None = None
    while True:
        wanted: list[Filter] = [("parent", "In", parents)]
        if after is not None:
            wanted.append(("id", "Gt", after))
        query: Query = {
            "rank_by": ("id", "asc"),
            "top_k": LISTING_PAGE,
            "filters": ("And", wanted),
            "include_attributes": ["parent", "blob", "section_sha"],
        }
        try:
            if after is None and not _holds_git_rows(namespace):
                return Success(found)
            response = namespace.multi_query(queries=[query])
        except NotFoundError:
            return Success(found)
        except TurbopufferError as error:
            return Failure(ProviderFailure(f"TurboPuffer query failed: {error}", retryable=True))
        rows = [row for result in response.results for row in result.rows or []]
        for row in rows:
            found.setdefault(_parent(row), set()).add(_kept(_copyable(row)))
        if len(rows) < LISTING_PAGE:
            return Success(found)
        after = str(rows[-1].id)


def _holds_git_rows(namespace: ContentNamespace) -> bool:
    """Raises `NotFoundError` for a namespace that does not exist."""
    response = namespace.multi_query(
        queries=[{"rank_by": ("id", "asc"), "top_k": 1, "filters": ("id", "Gte", GIT_ID)}]
    )
    rows = response.results[0].rows or [] if response.results else []
    return any(str(row.id).startswith(GIT_ID) for row in rows)


def _delete_namespace(namespace: ContentNamespace) -> None:
    try:
        _ = namespace.delete_all()
    except NotFoundError:
        return  # Already gone, or never written to.
