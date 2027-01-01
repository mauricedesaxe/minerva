"""Read the knowledge files a project declares, from its local checkout at one ref.

Only committed files count, read through Git at the project's ref, so a checkout's open edits and
its current branch never show up as settled. Nothing here writes, fetches or keeps a copy.
"""

import re
import shutil
import subprocess
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import islice
from pathlib import Path
from typing import NamedTuple

from returns.result import Failure, Result, Success

from lazar_library.chunking import (
    CHUNK_TOKENS,
    HEADING,
    fits_without_counting,
    lines_with_fences,
    split,
)
from lazar_library.environment import git_environment
from lazar_library.gemini import EMBEDDING_TOKEN_LIMIT
from lazar_library.metadata import KIND_TAG, PROJECT_TAG, STATUS_TAG, GitKind, Status
from lazar_library.workspaces import WORKSPACE

GIT_SECONDS = 20
_GIT = shutil.which("git") or "git"
_STATUS_LINES = 20
_STATUS_LINE = re.compile(
    r"^[ \t>*-]*status[ \t*]*:[ \t*]*([a-z]+)[*]*(?:[ \t,;(]+(\d{4}-\d{2}-\d{2}))?", re.IGNORECASE
)
_SCENE = re.compile(r"^~[ \t]+(\S.*?)[ \t]*$")
"""A dialogue script opens each scene with `~ name`, its only heading."""


@dataclass(frozen=True)
class GitPaths:
    """Files of one kind: `place` itself, or every file under it whose path ends in `suffix`."""

    kind: GitKind
    place: str
    suffix: str = ".md"

    def holds(self, path: str) -> bool:
        return path == self.place or (
            path.startswith(f"{self.place}/") and path.endswith(self.suffix)
        )


@dataclass(frozen=True)
class GitProject:
    name: str
    folder: str
    """The checkout's folder name beside the others."""
    ref: str
    """The branch that holds settled files: the remote's where work merges there, else the local."""
    paths: tuple[GitPaths, ...]
    workspaces: tuple[str, ...] = ()
    """Only a search of one of these reads the project's files. None named: every search does."""

    def __post_init__(self) -> None:
        for name in self.workspaces:
            _ = WORKSPACE.validate_python(name)

    def readable_in(self, workspaces: Collection[str] | None) -> bool:
        """Whether a search of these workspaces, or of every one when None, reads its files."""
        return (
            workspaces is None
            or not self.workspaces
            or not set(self.workspaces).isdisjoint(workspaces)
        )


@dataclass(frozen=True)
class GitHome:
    """Every project that declares files, and the folder their checkouts sit in."""

    root: Path = Path()
    projects: tuple[GitProject, ...] = ()


@dataclass(frozen=True)
class CheckoutUnavailable:
    reason: str


class GitFile(NamedTuple):
    project: str
    path: str
    kind: GitKind
    blob: str


@dataclass(frozen=True)
class Checkout:
    """A project's declared files at one commit."""

    project: GitProject
    folder: Path
    commit: str
    files: dict[str, GitFile]


class Section(NamedTuple):
    heading: str
    text: str


@dataclass(frozen=True)
class GitFacts:
    """What one file's content says about the file, with the status its own text states."""

    file: GitFile
    title: str
    status: Status | None
    status_day: date | None

    @property
    def tags(self) -> list[str]:
        named = [f"{PROJECT_TAG}{self.file.project}", f"{KIND_TAG}{self.file.kind}"]
        return named if self.status is None else [*named, f"{STATUS_TAG}{self.status}"]


@dataclass(frozen=True)
class GitText(GitFacts):
    """One file's content, cut where its headings are."""

    sections: tuple[Section, ...]


class Fetched(NamedTuple):
    """When a server that keeps clones last fetched one. Nothing here fetches."""

    at: str | None = None
    """When the last fetch that worked began, so the clone is at least as new as that."""
    failed_at: str | None = None
    """When the newest fetch began, if it failed. None once one works again."""


class LastChange(NamedTuple):
    git_sha: str
    day: date


def open_checkout(home: GitHome, project: GitProject) -> Result[Checkout, CheckoutUnavailable]:
    folder = home.root / project.folder
    if not folder.is_dir():
        return Failure(CheckoutUnavailable(f"No checkout of {project.name} on this computer."))
    head = run_git(folder, "rev-parse", "--verify", "--quiet", f"{project.ref}^{{commit}}")
    if isinstance(head, Failure):
        return Failure(CheckoutUnavailable(f"{project.name} has no {project.ref}."))
    commit = head.unwrap().decode().strip()
    return run_git(folder, "ls-tree", "-r", "-z", commit).map(
        lambda listing: Checkout(project, folder, commit, dict(_declared(project, listing)))
    )


def _declared(project: GitProject, listing: bytes) -> Iterator[tuple[str, GitFile]]:
    for entry in listing.decode("utf-8", "replace").split("\0"):
        meta, _, path = entry.partition("\t")
        kind = next((item.kind for item in project.paths if item.holds(path)), None)
        if kind is not None:
            _mode, type_, blob = meta.split()
            if type_ == "blob":
                yield path, GitFile(project.name, path, kind, blob)


def read_text(checkout: Checkout, file: GitFile) -> Result[GitText, CheckoutUnavailable]:
    return run_git(checkout.folder, "cat-file", "blob", file.blob).map(
        lambda blob: _parse(file, blob.decode("utf-8", "replace"))
    )


def _parse(file: GitFile, text: str) -> GitText:
    status, status_day = _stated_status(text)
    name = _title(text) or file.path
    sections = tuple(_sections(name, text)) or (Section("", name),)
    return GitText(file, name, status, status_day, sections)


def _title(text: str) -> str | None:
    headings = (HEADING.match(line) for line, fenced in lines_with_fences(text) if not fenced)
    return next((found.group(2) for found in headings if found and found.group(1) == "#"), None)


def last_change(checkout: Checkout, path: str) -> Result[LastChange, CheckoutUnavailable]:
    """The last commit that changed a file. Git walks history for it, which is far slower than
    reading the file, so an index run asks only for a file it is about to send, and a search only
    when a date filter has to judge a waiting file that states no day itself."""
    last = run_git(checkout.folder, "log", "-1", "--format=%H %cI", checkout.commit, "--", path)
    if isinstance(last, Failure):
        return last
    git_sha, _, committed = last.unwrap().decode().strip().partition(" ")
    if not committed:
        return Failure(CheckoutUnavailable(f"No commit of {checkout.project.name} names {path}."))
    return Success(LastChange(git_sha, datetime.fromisoformat(committed).astimezone(UTC).date()))


def replacements(checkout: Checkout) -> Result[str, CheckoutUnavailable]:
    """What `git replace` swaps in this repository, or "". Git then gives another content for the
    same id, so only the two together say what a file holds."""
    named = "--format=%(refname) %(objectname)"
    return run_git(checkout.folder, "for-each-ref", named, "refs/replace/").map(
        lambda listing: listing.decode().strip()
    )


def cut_history(checkout: Checkout) -> Result[str, CheckoutUnavailable]:
    """Where a shallow clone or a graft ends history early, or "". Deepening a clone changes a
    file's last change while the commit stays the same."""
    places = run_git(
        checkout.folder, "rev-parse", "--git-path", "shallow", "--git-path", "info/grafts"
    )
    return places.map(
        lambda names: "\n".join(
            place.read_text("utf-8", "replace").strip()
            for name in names.decode().splitlines()
            if (place := checkout.folder / name).is_file()
        ).strip()
    )


def _stated_status(text: str) -> tuple[Status | None, date | None]:
    """The first status line near the top. A word outside the four statuses is no status."""
    for line, fenced in islice(lines_with_fences(text), _STATUS_LINES):
        match = None if fenced else _STATUS_LINE.match(line)
        if match is None:
            continue
        word = match.group(1).lower()
        if word not in {str(status) for status in Status}:
            return None, None
        return Status(word), _day(match.group(2))
    return None, None


def _day(text: str | None) -> date | None:
    try:
        return None if text is None else date.fromisoformat(text)
    except ValueError:
        return None


def _sections(title: str, text: str) -> Iterator[Section]:
    """One section per heading, and more where one is too long to embed whole."""
    for heading, body in _by_heading(text):
        if body.strip():
            yield from (Section(heading, part) for part in _fitting(title, heading, body=body))


def _by_heading(text: str) -> Iterator[tuple[str, str]]:
    heading, lines = "", list[str]()
    for line, fenced in lines_with_fences(text):
        found = None if fenced else _SCENE.match(line) or HEADING.match(line)
        if found is None:
            lines.append(line)
            continue
        yield heading, "\n".join(lines)
        heading, lines = found.group(found.re.groups), []
    yield heading, "\n".join(lines)


def _fitting(title: str, heading: str, *, body: str) -> Sequence[str]:
    """Cut on bytes, never on a counted token, so reading a file costs no provider call."""
    name = title if heading in ("", title) else f"{title}: {heading}"
    budget = CHUNK_TOKENS
    while True:
        parts = [chunk.text for chunk in split(name, body, budget=budget)]
        if budget == 1 or all(fits_without_counting(part, EMBEDDING_TOKEN_LIMIT) for part in parts):
            return parts
        budget = budget // 2


def run_git(
    folder: Path, *arguments: str, seconds: int = GIT_SECONDS
) -> Result[bytes, CheckoutUnavailable]:
    """`GIT_*` variables of a caller, such as a hook's, would point Git at another repository. A
    server's stdin carries its protocol, and its terminal has nobody to answer an SSH question, so
    Git gets neither."""
    try:
        done = subprocess.run(  # noqa: S603  # Fixed subcommands; paths come from declared projects.
            [_GIT, "-C", str(folder), *arguments],
            capture_output=True,
            check=False,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            timeout=seconds,
            env=git_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return Failure(CheckoutUnavailable(f"Git did not answer in {folder.name}: {error}"))
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", "replace").strip() or f"exit {done.returncode}"
        return Failure(CheckoutUnavailable(f"Git failed in {folder.name}: {detail}"))
    return Success(done.stdout)
