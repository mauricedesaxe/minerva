"""Workspaces: every note and every version of it belongs to exactly one.

A key is unique inside its workspace, so the same key in two workspaces names two notes. A search
can be narrowed to a set of workspaces, and is narrowed before anything is ranked.
"""

from typing import Annotated

from pydantic import StringConstraints, TypeAdapter

SHARED = "shared"
"""The workspace of every note saved before workspaces existed, and of a save that names none."""

WORKSPACE_PATTERN = r"^[a-z0-9]+(?:_[a-z0-9]+)*$"
"""No dot, so a workspace's TurboPuffer namespace, `<library>.workspace.<workspace>`, can never
equal another library's namespace or a Git project's."""

Workspace = Annotated[str, StringConstraints(pattern=WORKSPACE_PATTERN, max_length=40)]
WORKSPACE = TypeAdapter[str](Workspace)
