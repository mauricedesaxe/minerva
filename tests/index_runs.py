"""Running the whole index against TurboPuffer and Gemini stand-ins, for tests of index runs."""

from collections.abc import Collection
from dataclasses import replace
from decimal import Decimal

from sqlalchemy.orm import Session

from lazar_library.gemini import GeminiClient
from lazar_library.git_files import GitHome
from lazar_library.runs import IndexRun, index_all
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini
from tests.host import LIBRARY
from tests.library_namespace import MemoryService

STRAY: dict[str, object] = {
    "id": "record:99",
    "vector": [0.5, 0.5, 0.5, 0.5],
    "collection": "note",
    "content": "x",
}
"""A row of a note saved after the backup a store was restored from."""


def run_index(
    session: Session,
    service: MemoryService,
    *,
    gemini: FakeGemini,
    home: GitHome,
    rebuild: bool = False,
    workspaces: Collection[str] | None = None,
) -> IndexRun:
    target = SearchIndex(service.index, GeminiClient("test", post=gemini), dims=4)
    return index_all(
        session,
        target,
        library=replace(LIBRARY, git=home),
        max_usd=Decimal(1),
        rebuild=rebuild,
        workspaces=workspaces,
    )


def held_rows(service: MemoryService) -> dict[str, list[str]]:
    return {name: sorted(held.rows) for name, held in service.held.items() if held.rows}
