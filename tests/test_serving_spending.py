"""The shared library's plan: no order of searches, index runs and failures lets a server pay more
in a day than it was allowed, checked in every case up to a bound on the real code."""

import shutil
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import product
from pathlib import Path
from typing import override

import pytest
import requests
from fastmcp.exceptions import ToolError

from lazar_library.gemini import GeminiClient
from lazar_library.library import Library
from lazar_library.saving import put_record
from lazar_library.search import SearchMode
from lazar_library.serving.background import Background, Indexing
from lazar_library.serving.clones import Clones
from lazar_library.serving.server_file import beside
from lazar_library.serving.spending import DailyBudget
from lazar_library.serving.tools import Tools
from lazar_library.store import DB_FILE
from lazar_library.store_records import RecordInput
from lazar_library.vectors import SearchIndex
from tests.fakes import FakeGemini, FakeResponse
from tests.library_namespace import MemoryService

PAID_CALLS = tuple(product(("search", "index"), ("paid", "refused", "lost", "crash")))
QUERY = "mint tea " * 111
NOTE_TOKENS = 1300
DAY_TOKENS = 2500
INDEXING_TOKENS = 2250
"""A day fits two searches, or one and an index run, where nine tenths is all that indexing gets."""


class _Crash(Exception):
    pass


class _CountedGemini(FakeGemini):
    """Bills a token for each byte, the most a text can be, and answers as it is told to."""

    def __init__(self) -> None:
        super().__init__()
        self.count: Callable[[str], int] = lambda text: len(text.encode())
        self.outcome: str = "paid"
        self.billed: int = 0
        self.tries: int = 0

    @override
    def __call__(
        self, url: str, *, headers: dict[str, str], json: dict[str, object], timeout: int
    ) -> FakeResponse:
        if url.endswith(":countTokens"):
            return super().__call__(url, headers=headers, json=json, timeout=timeout)
        self.tries += 1
        if self.tries == 1:
            raise requests.ConnectTimeout("Gemini was not reached")
        if self.tries == 2 or self.outcome == "refused":
            return FakeResponse({"error": {"message": "busy"}}, 503)
        before = len(self.embedded)
        answered = super().__call__(url, headers=headers, json=json, timeout=timeout)
        self.billed += sum(len(text.encode()) for text in self.embedded[before:])
        if self.outcome == "lost":
            raise requests.ReadTimeout("no answer")
        if self.outcome == "crash":
            raise _Crash
        return answered


def _save_note(data_dir: Path, number: int) -> None:
    library = Library()
    note = RecordInput(
        collection="note",
        key=f"idea:{number}",
        title="Tea",
        text=f"{number} ".ljust(NOTE_TOKENS - len("Tea\n\n"), "x"),
        data={"kind": "idea"},
    )
    with library.session(data_dir) as session:
        _ = put_record(
            session, note, collections=library.collections, request_key=str(number)
        ).unwrap()


def _tokens(usd: Decimal) -> Decimal:
    return usd * 1_000_000 / Decimal("0.15")


@pytest.mark.parametrize("first", PAID_CALLS, ids="-".join)
def test_no_order_of_searches_index_runs_and_crashes_passes_the_daily_limit(
    tmp_path: Path, first: tuple[str, str]
) -> None:
    """Every order of up to three calls of the real search and the real index run. Each first fails
    to reach Gemini, then is told to wait, and then is answered, refused for good, billed without
    an answer, or cut off by a crash."""
    today = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    limit = Decimal(DAY_TOKENS) * Decimal("0.15") / 1_000_000
    library = Library()
    start = tmp_path / "start"
    start.mkdir()
    with library.session(start):
        pass
    # Each step is checked, so the orders of three hold every shorter one.
    orders = tuple(product((first,), PAID_CALLS, PAID_CALLS))
    for number, order in enumerate(orders):
        data_dir = tmp_path / str(number)
        _ = shutil.copytree(start, data_dir)
        file = beside(data_dir, DB_FILE)
        budget = DailyBudget(file, limit, lambda: today)
        gemini, clones, rows = _CountedGemini(), Clones(library.git, file), MemoryService()
        target = SearchIndex(
            rows.index, GeminiClient("gemini-key", post=gemini, sleep=lambda _: None)
        )
        background = Background(
            library, data_dir, clones=clones, indexing=Indexing(target, budget), fetch_seconds=0
        )
        tools = Tools(library, data_dir, clones, budget, rows.index, target, background)
        waiting = 0
        for step, (call, outcome) in enumerate(order):
            gemini.outcome, gemini.tries = outcome, 0
            before = gemini.billed
            if call == "index":
                _save_note(data_dir, step)
                waiting += 1
            wanted = len(QUERY) if call == "search" else waiting * NOTE_TOKENS
            allowed = before + wanted <= (DAY_TOKENS if call == "search" else INDEXING_TOKENS)
            try:
                if call == "search":
                    _ = tools.search(query=QUERY, mode=SearchMode.SEMANTIC)
                else:
                    background.work()
                answered = call == "index" or (allowed and outcome == "paid")
                assert answered, order
            except ToolError as error:
                assert str(error).startswith("daily_limit: ") == (not allowed), order
            except _Crash:
                assert allowed, order
                assert outcome == "crash", order
            assert (gemini.tries > 0) == allowed, order
            billed = wanted if allowed and outcome != "refused" else 0
            assert gemini.billed == before + billed <= DAY_TOKENS, order
            assert _tokens(budget.spent()) == gemini.billed, order
            if call == "index" and allowed and outcome == "paid":
                waiting = 0
        tomorrow = DailyBudget(file, limit, lambda: today + timedelta(minutes=1))
        assert tomorrow.spent() == 0
        shutil.rmtree(data_dir)
    assert len(orders) == 64
