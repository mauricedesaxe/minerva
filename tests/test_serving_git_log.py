"""What the server says in its log when it starts."""

from dataclasses import replace
from pathlib import Path

import pytest

from lazar_library.environment import Settings
from lazar_library.git_files import GitHome
from lazar_library.library import Library
from lazar_library.serving.server import create_server
from tests.git_repository import PROJECT


def test_the_server_says_which_git_projects_everyone_reads(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The workspaces plan: a Git project that names no workspaces stays readable by everyone,
    and the server says so in its log."""
    home = GitHome(
        tmp_path / "projects", (PROJECT, replace(PROJECT, name="ledger", workspaces=("hr",)))
    )
    settings = Settings.model_validate({"LAZAR_LIBRARY_DATA_DIR": tmp_path})
    _ = create_server(Library(git=home), settings)
    said = [record.getMessage() for record in caplog.records]
    assert [line for line in said if "Git project" in line] == [
        "The Git project teapot names no workspaces, so everyone who may call this server reads "
        + "its files."
    ]
