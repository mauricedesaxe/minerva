"""A real Git repository whose decisions and scripts the library declares."""

import shutil
import subprocess
from pathlib import Path

from lazar_library.environment import git_environment
from lazar_library.git_files import GitHome, GitPaths, GitProject
from lazar_library.metadata import GitKind

_GIT = shutil.which("git") or "git"
PROJECT = GitProject(
    "teapot",
    "teapot",
    "refs/heads/main",
    (GitPaths(GitKind.DECISION, "decisions"), GitPaths(GitKind.STORY, "acts", ".dialogue")),
)


class Repository:
    """A real Git checkout. Each commit is dated on `day`."""

    day: str = "2026-11-25"

    def __init__(self, root: Path) -> None:
        self.home = GitHome(root, (PROJECT,))
        self.folder = root / PROJECT.folder
        self.folder.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *arguments: str) -> str:
        dates = {
            "GIT_AUTHOR_DATE": f"{self.day}T10:00:00Z",
            "GIT_COMMITTER_DATE": f"{self.day}T10:00:00Z",
        }
        names = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
        done = subprocess.run(  # noqa: S603  # Fixed Git subcommands on a temporary repository.
            [_GIT, *names, "-c", "commit.gpgsign=false", *arguments],
            cwd=self.folder,
            env=git_environment() | dates,
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        """Write each file, or remove the ones given as None, and commit the lot."""
        for path, text in files.items():
            place = self.folder / path
            if text is None:
                place.unlink(missing_ok=True)
                continue
            place.parent.mkdir(parents=True, exist_ok=True)
            _ = place.write_text(text)
        _ = self.git("add", "-A")
        _ = self.git("commit", "-q", "--allow-empty", "-m", "Change")
        return self.git("rev-parse", "HEAD")
