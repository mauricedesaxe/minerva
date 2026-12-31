"""Fetch the clones that declared Git files are read from, and remember when.

Only the branch a project is read at is fetched, onto the ref it is read from. A plain `git fetch`
can leave that ref where it was, as in a bare clone, and the answer would look fresher than it is.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import NamedTuple

from pydantic import TypeAdapter
from returns.result import Failure, Result, Success

from lazar_library.git_files import CheckoutUnavailable, Fetched, GitHome, GitProject, run_git
from lazar_library.serving.server_file import ServerFile

FETCH_SECONDS = 120
_REMOTE = "refs/remotes/"
_BRANCH = "refs/heads/"
_REMEMBER = """
INSERT INTO fetches (project, fetched_at, failed_at) VALUES (?, ?, ?)
ON CONFLICT (project) DO UPDATE SET
    failed_at = excluded.failed_at, fetched_at = coalesce(excluded.fetched_at, fetched_at)
"""
_FETCHES = TypeAdapter(list[tuple[str, str | None, str | None]])


class _Source(NamedTuple):
    remote: str
    refspec: str


@dataclass(frozen=True)
class Clones:
    home: GitHome
    file: ServerFile
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    def fetched(self) -> dict[str, Fetched]:
        with self.file.read() as rows:
            found = (
                []
                if rows is None
                else rows.execute("SELECT project, fetched_at, failed_at FROM fetches").fetchall()
            )
        known = {name: Fetched(at, failed) for name, at, failed in _FETCHES.validate_python(found)}
        return {project.name: known.get(project.name, Fetched()) for project in self.home.projects}

    def fetch(self) -> dict[str, str]:
        """Fetch every project that has somewhere to fetch from. Returns why each failed one did."""
        failures: dict[str, str] = {}
        for project in self.home.projects:
            source = _source(self.home, project)
            if source is None:
                continue
            began = self.now().isoformat()
            done = _fetch(self.home, project, source=source)
            if isinstance(done, Failure):
                failures[project.name] = done.failure().reason
            self._remember(project.name, began, worked=isinstance(done, Success))
        return failures

    def _remember(self, project: str, began: str, *, worked: bool) -> None:
        with self.file.write() as rows:
            _ = rows.execute(
                _REMEMBER,
                (project, began if worked else None, None if worked else began),
            )


def _source(home: GitHome, project: GitProject) -> _Source | None:
    """None for a branch that no fetch may move: one of a working checkout, or of a clone that
    others push to and that has no remote."""
    folder = home.root / project.folder
    if not folder.is_dir():
        return None
    listed = run_git(folder, "remote")
    remotes = listed.unwrap().decode().split() if isinstance(listed, Success) else []
    for remote in remotes:
        tracked = f"{_REMOTE}{remote}/"
        if project.ref.startswith(tracked):
            branch = project.ref.removeprefix(tracked)
            return _Source(remote, f"+{_BRANCH}{branch}:{project.ref}")
    bare = run_git(folder, "rev-parse", "--is-bare-repository")
    if bare.value_or(b"").strip() == b"true" and project.ref.startswith(_BRANCH) and remotes:
        remote = "origin" if "origin" in remotes else remotes[0]
        return _Source(remote, f"+{project.ref}:{project.ref}")
    return None


def _fetch(
    home: GitHome, project: GitProject, *, source: _Source
) -> Result[bytes, CheckoutUnavailable]:
    return run_git(
        home.root / project.folder,
        "fetch",
        "--quiet",
        "--no-tags",
        source.remote,
        source.refspec,
        seconds=FETCH_SECONDS,
    )
