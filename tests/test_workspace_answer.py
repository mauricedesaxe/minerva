"""The workspaces plan, on the answer the command and the server show: a note moved
to another workspace after a search found it, before the answer is written, is left out in every
mode, never shown with the new workspace's name and record."""

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from returns.result import Result, Success

from lazar_library import answering
from lazar_library.answering import answer
from lazar_library.filters import SearchFilters
from lazar_library.gemini import GeminiClient
from lazar_library.git_files import GitHome
from lazar_library.local_search import search_local
from lazar_library.runs import index_all
from lazar_library.saving import put_record
from lazar_library.search import Answer, SearchFailure, search
from lazar_library.store import open_session
from lazar_library.store_moves import move
from lazar_library.store_records import RecordInput
from lazar_library.vectors import SearchIndex
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini
from tests.host import LIBRARY
from tests.library_namespace import MemoryService

TEA = RecordInput(
    collection="note",
    key="idea:mint-tea",
    title="Mint tea",
    text="Offer mint tea after dinner.",
    data={"kind": "idea"},
)
NO_GIT = replace(LIBRARY, git=GitHome(Path("/nonexistent"), ()))


@pytest.mark.parametrize("mode", ["local", "keyword", "semantic"])
def test_a_note_moved_between_the_search_and_its_answer_is_left_out(
    tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    service = MemoryService()
    with open_session(tmp_path) as store:
        saved = put_record(
            store.session, TEA, collections=LIBRARY.collections, request_key="tea", workspace=SHARED
        )
        assert isinstance(saved, Success)
        target = SearchIndex(service.index, GeminiClient("test", post=FakeGemini()), dims=4)
        _ = index_all(store.session, target, library=NO_GIT, max_usd=Decimal(1))

    def then_moved[**P](
        found: Callable[P, Result[Answer, SearchFailure]],
    ) -> Callable[P, Result[Answer, SearchFailure]]:
        def run(*args: P.args, **kwargs: P.kwargs) -> Result[Answer, SearchFailure]:
            result = found(*args, **kwargs)
            assert [hit.score > 0 for hit in result.unwrap().hits] == [True]
            with open_session(tmp_path) as other:
                moved = move(
                    other.session,
                    "note",
                    key=TEA.key,
                    source=SHARED,
                    target="garden",
                    request_key="m",
                )
                assert isinstance(moved, Success)
            return result

        return run

    monkeypatch.setattr(answering, "search_local", then_moved(search_local))
    monkeypatch.setattr(answering, "search", then_moved(search))
    shown = answer(
        NO_GIT,
        tmp_path,
        index=None if mode == "local" else service.index,
        vector=[1.0, 0.0, 0.0, 0.0] if mode == "semantic" else None,
        text="mint tea",
        top_k=10,
        filters=SearchFilters(workspaces=(SHARED,)),
    ).unwrap()
    assert shown["hits"] == []
