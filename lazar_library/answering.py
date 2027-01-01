"""Run one search and write its answer as the JSON a person or an agent reads, for the command and
the server alike."""

from collections.abc import Mapping
from pathlib import Path

from pydantic import ValidationError
from returns.result import Failure, Result, Success
from sqlalchemy.orm import Session

from lazar_library.filters import SearchFilters
from lazar_library.git_files import Fetched, GitHome
from lazar_library.library import Library
from lazar_library.local_search import search_local
from lazar_library.namespace import Namespaces
from lazar_library.search import Answer, GitHit, RecordHit, SearchFailure, Waiting, search
from lazar_library.store import one_moment
from lazar_library.store_records import RecordRef, resolve
from lazar_library.store_records_models import Record

_UNMATCHED_NAMED = 20


def answer(
    library: Library,
    data_dir: Path,
    *,
    index: Namespaces | None,
    vector: list[float] | None,
    text: str,
    top_k: int,
    filters: SearchFilters,
    fetched: Mapping[str, Fetched] | None = None,
) -> Result[dict[str, object], SearchFailure]:
    """Search TurboPuffer's `index`, by meaning too when a `vector` is given. Without one, search
    by word on this computer, in the word indexes kept beside the store. `fetched` is what a server
    that keeps the clones knows of each. With it, the answer names the commit that was searched and
    its age, for a reader who has no checkout."""
    with library.session(data_dir) as session:
        found = (
            search_local(session, catalog=library.catalog, text=text, top_k=top_k, filters=filters)
            if index is None
            else search(
                session,
                index,
                catalog=library.catalog,
                text=text,
                top_k=top_k,
                vector=vector,
                filters=filters,
            )
        )
        if isinstance(found, Failure):
            return found
        with one_moment(session):
            return Success(
                _render(session, found.unwrap(), fetched=fetched, home=library.git, filters=filters)
            )


def _render(
    session: Session,
    answer: Answer,
    *,
    fetched: Mapping[str, Fetched] | None,
    home: GitHome,
    filters: SearchFilters,
) -> dict[str, object]:
    """Runs in one view of the store, which each record hit's workspace is checked against again
    and its record read from: a note moved after the search found it is left out, never shown with
    its new workspace's name."""
    return {
        "mode": str(answer.mode),
        "hits": [
            _hit(session, hit, answer=answer, fetched=fetched, home=home)
            for hit in answer.hits
            if isinstance(hit, GitHit) or _still_in(session, hit, filters=filters)
        ],
        "searched": {
            "library": _waiting(answer.records),
            "git": {
                name: {
                    "commit": project.commit,
                    "unavailable": project.unavailable,
                    **_waiting(project.waiting),
                    **_freshness(fetched, name),
                }
                for name, project in answer.git.items()
            },
        },
    }


def _freshness(fetched: Mapping[str, Fetched] | None, project: str) -> dict[str, object]:
    if fetched is None:
        return {}
    known = fetched.get(project, Fetched())
    return {"fetched_at": known.at, "fetch_failed_at": known.failed_at}


def _hit(
    session: Session,
    hit: RecordHit | GitHit,
    *,
    answer: Answer,
    fetched: Mapping[str, Fetched] | None,
    home: GitHome,
) -> dict[str, object]:
    """A record names its workspace. A Git file names its project's, or none when every search
    reads it."""
    shared = {"score": hit.score, "index_state": str(hit.state)}
    if isinstance(hit, GitHit):
        pointer = hit.pointer
        return {
            "home": "git",
            "workspaces": next(
                (
                    list(item.workspaces) or None
                    for item in home.projects
                    if item.name == pointer.repo
                ),
                None,
            ),
            "pointer": {
                "repo": pointer.repo,
                "path": pointer.path,
                "heading": pointer.heading,
                "title": pointer.title,
                "git_sha": pointer.git_sha,
            },
            **shared,
            **_searched_commit(answer, fetched, project=pointer.repo),
        }
    return {
        "home": "library",
        "workspace": hit.workspace,
        "record": resolve(session, RecordRef(id=hit.record_id, version=hit.version)),
        "section": hit.section,
        **shared,
    }


def _still_in(session: Session, hit: RecordHit, *, filters: SearchFilters) -> bool:
    row = session.get(Record, hit.record_id, populate_existing=True)
    if row is None or row.workspace != hit.workspace:
        return False
    return filters.workspaces is None or row.workspace in filters.workspaces


def _searched_commit(
    answer: Answer, fetched: Mapping[str, Fetched] | None, *, project: str
) -> dict[str, object]:
    """`git_sha` is the last commit that changed the file, which can be far older than the one the
    search read."""
    if fetched is None:
        return {}
    searched = answer.git.get(project)
    commit = None if searched is None else searched.commit
    return {"searched_commit": commit, "fetched_at": fetched.get(project, Fetched()).at}


def _waiting(waiting: Waiting) -> dict[str, object]:
    return {
        "pending": waiting.total,
        "pending_unmatched": len(waiting.unmatched),
        "pending_unmatched_names": list(waiting.unmatched[:_UNMATCHED_NAMED]),
    }


def problems(error: ValidationError) -> str:
    """Each problem by field. Pydantic's own text would repeat the values it refused."""
    return "; ".join(
        f"{'.'.join(str(part) for part in item['loc']) or 'the input'}: {item['msg']}"
        for item in error.errors()
    )
