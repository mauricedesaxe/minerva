"""The shared library's plan: a server indexes new saves by itself, for search by meaning, and never
pays more in a day than it was allowed."""

import threading
import time
from decimal import Decimal
from pathlib import Path

import pytest

from lazar_library.library import Library
from lazar_library.serving.background import Background, Indexing
from lazar_library.serving.clones import Clones
from lazar_library.serving.options import Limits
from lazar_library.serving.server_file import beside
from lazar_library.serving.spending import DailyBudget
from lazar_library.store import DB_FILE
from lazar_library.vectors import SearchIndex
from tests.served import KEYS, TEA, Called, Services, serving, token_for


def test_a_save_is_indexed_by_itself_and_found_by_meaning(tmp_path: Path) -> None:
    services = Services()
    with serving(tmp_path, services=services) as caller:
        token = token_for(tmp_path, "ada")

        def wait_for_a_run_that_embedded(notes: int) -> None:
            deadline = time.monotonic() + 30
            while True:
                last = caller.call(token, "index_status", arguments={}).body["last_run"]
                if isinstance(last, dict) and last["embedded"] == notes:
                    return
                assert time.monotonic() < deadline
                time.sleep(0.01)

        wait_for_a_run_that_embedded(0)
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
        wait_for_a_run_that_embedded(1)
        status = caller.call(token, "index_status", arguments={}).body
        found = caller.call(token, "search", arguments={"query": "herbal drinks"}).body
        after = caller.call(token, "index_status", arguments={}).body
    assert (status["search_by_meaning"], status["records_waiting"]) == (True, 0)
    assert found["mode"] == "semantic"
    assert services.gemini.embedded[-1] == "herbal drinks"
    assert Decimal(str(status["spent_today_usd"])) > 0
    assert Decimal(str(after["spent_today_usd"])) > Decimal(str(status["spent_today_usd"]))


def test_with_the_daily_limit_used_up_only_free_searches_run(tmp_path: Path) -> None:
    services = Services()
    with serving(tmp_path, services=services, limits=Limits(max_usd_per_day=Decimal(0))) as caller:
        token = token_for(tmp_path, "ada")
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
        said = caller.call(token, "search", arguments={"query": "mint tea"}).error
        local = caller.call(token, "search", arguments={"query": "mint tea", "mode": "local"}).body
    assert said.startswith("daily_limit: ")
    assert local["mode"] == "local"
    assert services.gemini.embedded == []


def _indexing(tmp_path: Path, services: Services, *, limit: str) -> tuple[Background, DailyBudget]:
    library = Library()
    budget = DailyBudget(beside(tmp_path, DB_FILE), Decimal(limit))
    client = services.providers.gemini("gemini-key")
    target = SearchIndex(services.index, client)
    clones = Clones(library.git, beside(tmp_path, DB_FILE))
    background = Background(
        library, tmp_path, clones=clones, indexing=Indexing(target, budget), fetch_seconds=0
    )
    return background, budget


def test_indexing_leaves_a_share_of_the_day_for_searches(tmp_path: Path) -> None:
    """The note costs $0.00038, which is inside the limit and above nine tenths of it."""
    words = "mint tea " * 1800
    with serving(tmp_path) as caller:
        long = TEA | {"text": words, "request_key": "first"}
        assert not caller.call(token_for(tmp_path, "ada"), "save", arguments=long).failed
    services = Services()
    background, budget = _indexing(tmp_path, services, limit="0.0004")
    background.work()
    assert background.last_run is not None
    assert background.last_run.stopped is not None
    assert services.gemini.embedded == []
    assert budget.spent() == 0

    background, budget = _indexing(tmp_path, services, limit="0.0100")
    background.work()
    assert background.last_run is not None
    assert (background.last_run.embedded, background.last_run.stopped) == (1, None)
    assert budget.spent() == Decimal(background.last_run.cost_usd) > 0


def test_a_run_that_fails_counts_what_it_may_have_paid(tmp_path: Path) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
    services = Services()
    services.rows.failing_writes = {1, 2, 3}
    background, budget = _indexing(tmp_path, services, limit="1")
    background.work()
    assert background.last_run is not None
    assert background.last_run.stopped is not None
    paid = Decimal(len(services.gemini.embedded[0]) // 4) * Decimal("0.15") / 1_000_000
    assert paid <= budget.spent() < Decimal("0.001")


def test_a_run_that_breaks_off_gives_back_what_it_did_not_spend(tmp_path: Path) -> None:
    """Else one busy moment of the store would stop indexing until the next day."""
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")
        assert not caller.call(token, "save", arguments=TEA | {"request_key": "first"}).failed
    services = Services()

    def break_off() -> None:
        raise RuntimeError("the store is busy")

    services.rows.after_write = break_off
    background, budget = _indexing(tmp_path, services, limit="1")
    with pytest.raises(RuntimeError, match="the store is busy"):
        background.work()
    assert 0 < budget.spent() < Decimal("0.001")


def _save(tmp_path: Path, **changes: str) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada", new_token=True)
        assert not caller.call(
            token, "save", arguments=TEA | {"request_key": "1", **changes}
        ).failed


def test_a_search_that_pays_during_an_index_run_keeps_its_share(tmp_path: Path) -> None:
    """The run sees enough left at first. When it is about to pay $0.0001, the day would still hold
    that, and the nine tenths for indexing would not."""
    _save(tmp_path, text="mint tea " * 300)
    services = Services()
    background, budget = _indexing(tmp_path, services, limit="0.00042")
    count = services.gemini.count

    def meanwhile(text: str) -> int:
        assert budget.reserve(Decimal("0.0003"), up_to=budget.limit) is not None
        return count(text)

    services.gemini.count = meanwhile
    background.work()
    assert services.gemini.embedded == []
    assert background.last_run is not None
    assert (background.last_run.embedded, background.last_run.cost_usd) == (0, "0")
    assert "today" in str(background.last_run.stopped)
    assert budget.spent() == Decimal("0.0003")


def test_a_search_that_fails_at_the_free_count_costs_nothing(tmp_path: Path) -> None:
    services = Services()
    with serving(tmp_path, services=services) as caller:
        token = token_for(tmp_path, "ada")
        services.gemini.refused_calls = {1}
        said = caller.call(token, "search", arguments={"query": "mint tea"}).error
        status = caller.call(token, "index_status", arguments={}).body
    assert "embedding refused" in said
    assert Decimal(str(status["spent_today_usd"])) == 0


def test_without_a_gemini_key_keyword_search_still_uses_the_index(tmp_path: Path) -> None:
    """The README says that only search by meaning needs Gemini."""
    _save(tmp_path)
    services = Services()
    _indexing(tmp_path, services, limit="1")[0].work()
    keys = {name: value for name, value in KEYS.items() if name != "GEMINI_API_KEY"}
    with serving(tmp_path, services=services, keys=keys) as caller:
        token = token_for(tmp_path, "ben")

        def search(**mode: str) -> Called:
            return caller.call(token, "search", arguments={"query": "mint", **mode})

        found = search(mode="keyword").body
        refused = search(mode="semantic").error
        usual = search().body
        status = caller.call(token, "index_status", arguments={}).body
    assert found["mode"] == "keyword"
    assert isinstance(found["hits"], list)
    assert len(found["hits"]) == 1
    assert refused.startswith("index_unconfigured: ")
    assert usual["mode"] == "local"
    assert (status["search_by_meaning"], status["records_waiting"]) == (False, 0)


def test_a_burst_of_saves_is_indexed_by_one_run(tmp_path: Path) -> None:
    """A save that lands while the burst settles is in the next run, so it asks for no other."""
    services = Services()
    library = Library()
    file = beside(tmp_path, DB_FILE)
    background = Background(
        library,
        tmp_path,
        clones=Clones(library.git, file),
        indexing=Indexing(
            SearchIndex(services.index, services.providers.gemini("gemini-key")),
            DailyBudget(file, Decimal(1)),
        ),
        fetch_seconds=0,
        settle_seconds=1.0,
    )
    writing = threading.Event()
    asked_again: list[bool] = []

    def look() -> None:
        asked_again.append(background.woken.is_set())
        writing.set()

    with library.session(tmp_path):
        pass
    with background.running():
        deadline = time.monotonic() + 30
        while background.last_run is None:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        _save(tmp_path)
        services.rows.after_write = look
        background.woken.set()
        time.sleep(0.1)
        background.woken.set()
        assert writing.wait(30)
    assert asked_again[0] is False


def test_a_server_that_stops_in_the_middle_of_a_run_pays_for_nothing_more(tmp_path: Path) -> None:
    with serving(tmp_path) as caller:
        token = token_for(tmp_path, "ada")
        assert not caller.call(
            token, "save", arguments=TEA | {"text": "mint tea " * 300, "request_key": "first"}
        ).failed
    services = Services()
    counting, go_on = threading.Event(), threading.Event()
    count = services.gemini.count

    def slowly(text: str) -> int:
        counting.set()
        assert go_on.wait(30)
        return count(text)

    services.gemini.count = slowly
    background, budget = _indexing(tmp_path, services, limit="1")
    with background.running():
        assert counting.wait(30)
        assert budget.spent() == 0
        threading.Timer(0.2, go_on.set).start()
    assert services.gemini.embedded == []
    assert budget.spent() == 0
