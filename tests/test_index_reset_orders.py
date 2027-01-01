"""Rule R4: a rebuild, once asked, empties each workspace it names at the next run that reaches
that workspace, however many runs break off or run elsewhere first, even when the store holds no
note in it. A run empties no workspace no unfinished rebuild names, and every note of a workspace
it empties is sent again. Checked for every order of up to three runs, on a store whose shared
workspace holds an indexed note and whose garden holds no note but a stray row in its namespace.

The rule is about orders of runs, but each run here is one real `index_all` on stand-ins, so every
order up to the bound runs on the real code itself; a written spec of the same six kinds of run
would check the same orders with less of the code."""

import itertools
from collections.abc import Collection
from pathlib import Path

from returns.result import Success

from lazar_library.git_files import GitHome
from lazar_library.git_index import upsert_rows
from lazar_library.search import RecordHit, search
from lazar_library.store import open_session
from lazar_library.workspaces import SHARED
from tests.fakes import FakeGemini
from tests.host import LIBRARY
from tests.index_runs import STRAY, held_rows, run_index
from tests.library_namespace import MemoryService
from tests.workspace_notes import ROSES, TEA, save

EVERY = "every"
RUNS: dict[str, tuple[bool, Collection[str] | None, bool]] = {
    "rebuild garden, breaks off": (True, {"garden"}, True),
    "rebuild every workspace, breaks off": (True, None, True),
    "index shared": (False, {SHARED}, False),
    "index garden": (False, {"garden"}, False),
    "index garden and shared": (False, {"garden", SHARED}, False),
    "index": (False, None, False),
}
"""Each run: whether it rebuilds, the workspaces it names, and whether emptying garden fails."""


def _asked_after(asked: set[str], name: str) -> set[str]:
    """The rebuilds still asked after a run, worked out from the rule alone."""
    rebuild, workspaces, breaks = RUNS[name]
    if rebuild:
        return asked | {EVERY if workspaces is None else "garden"} if breaks else asked
    if workspaces is None:
        return set()
    return asked - set(workspaces)


def _emptied(asked: set[str], name: str, *, workspace: str) -> bool:
    """Whether a run empties `workspace`, worked out from the rule alone. Emptying garden comes
    first and is what breaks, so a run that breaks empties nothing."""
    rebuild, workspaces, breaks = RUNS[name]
    if breaks:
        return False
    reaches = workspaces is None or workspace in workspaces
    return reaches and bool((asked | ({workspace} if rebuild else set())) & {EVERY, workspace})


def test_a_rebuild_empties_each_workspace_it_names_at_the_next_run_that_reaches_it(
    tmp_path: Path,
) -> None:
    checked = 0
    for size in range(4):
        for order in itertools.product(RUNS, repeat=size):
            service, gemini = MemoryService(), FakeGemini()
            home = GitHome(tmp_path / "none", ())
            case = tmp_path / str(checked)
            case.mkdir()
            with open_session(case) as store:
                session = store.session
                save(session, TEA, workspace=SHARED)
                _ = run_index(session, service, gemini=gemini, home=home)
                shared = service.namespace("tea-notes.workspace.shared")
                garden = service.namespace("tea-notes.workspace.garden")
                assert isinstance(upsert_rows(garden, [STRAY]), Success)
                asked: set[str] = set()
                stray = True
                for name in order:
                    rebuild, workspaces, breaks = RUNS[name]
                    if breaks:
                        garden.failing_writes.add(garden.writes + 1)
                    writes = shared.writes
                    run = run_index(
                        session,
                        service,
                        gemini=gemini,
                        home=home,
                        rebuild=rebuild,
                        workspaces=workspaces,
                    )
                    stray = stray and not _emptied(asked, name, workspace="garden")
                    refilled = _emptied(asked, name, workspace=SHARED)
                    asked = _asked_after(asked, name)
                    observed = (
                        run.stopped is not None,
                        "record:99" in garden.rows,
                        shared.writes != writes,
                        "record:1" in shared.rows,
                    )
                    assert observed == (breaks, stray, refilled, True), order
            checked += 1
    assert checked == 259


def test_a_rebuild_that_breaks_after_emptying_one_workspace_keeps_its_notes_findable(
    tmp_path: Path,
) -> None:
    """Garden is emptied first and shared's delete fails. Garden's note counts as waiting, so a
    keyword search still finds it in the store, and the next run puts both workspaces back."""
    service, gemini, home = MemoryService(), FakeGemini(), GitHome(tmp_path / "none", ())
    with open_session(tmp_path) as store:
        session = store.session
        save(session, TEA, workspace=SHARED)
        save(session, ROSES, workspace="garden")
        _ = run_index(session, service, gemini=gemini, home=home)
        held = held_rows(service)
        shared = service.namespace("tea-notes.workspace.shared")
        shared.failing_writes.add(shared.writes + 1)

        broken = run_index(session, service, gemini=gemini, home=home, rebuild=True)
        found = search(session, service.index, catalog=LIBRARY.catalog, text="roses", top_k=3)

        assert (broken.stopped is not None, broken.pending) == (True, 2)
        assert "tea-notes.workspace.garden" not in held_rows(service)
        assert isinstance(found, Success)
        hits = [hit for hit in found.unwrap().hits if isinstance(hit, RecordHit)]
        assert [(hit.record_id, hit.workspace) for hit in hits] == [(2, "garden")]
        assert len(hits) == len(found.unwrap().hits)
        finished = run_index(session, service, gemini=gemini, home=home)
        assert (finished.stopped, finished.pending, held_rows(service)) == (None, 0, held)
