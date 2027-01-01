"""The load test's own checks: a lost save is counted, a run that may not be published never is,
and the page claims only what was measured. The whole run, against the real image, is the Load
test workflow."""

import asyncio
import itertools
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TypedDict, override

import httpx
import pytest
from pydantic import ValidationError

from lazar_library.library import Library
from lazar_library.saving import put_record
from lazar_library.serving.callers import holder
from lazar_library.serving.server_file import beside
from lazar_library.store import write
from lazar_library.store_records import RecordInput, get
from lazar_library.workspaces import SHARED
from tools.loadtest import inside, scenarios
from tools.loadtest.__main__ import RemoteOptions, durability_a_after, parse_arguments, shown
from tools.loadtest.drive import Call, Drive, Pace
from tools.loadtest.inside import Saved, pack, pack_keys
from tools.loadtest.measure import (
    DurabilityA,
    DurabilityB,
    Facts,
    Hold,
    Kill,
    Load,
    Probe,
    Replaced,
    Results,
    Store,
    Times,
    holes,
    missing_seconds,
    percentile,
    usage,
)
from tools.loadtest.report import DIAGNOSTIC, broken, page
from tools.loadtest.scenarios import (
    Killed,
    NotKilled,
    after_the_move,
    held_write,
    kill_during_a_hold,
    same_origin,
)
from tools.loadtest.target import RemoteTarget

INSIDE = Path(inside.__file__)


def _inside(data_dir: Path, *arguments: str) -> list[dict[str, object]]:
    done = subprocess.run(  # noqa: S603  # This interpreter and the script beside the test.
        [sys.executable, str(INSIDE), *arguments],
        stdout=subprocess.PIPE,
        text=True,
        check=True,
        env={**os.environ, "LAZAR_LIBRARY_DATA_DIR": str(data_dir)},
    )
    return [json.loads(line) for line in done.stdout.splitlines()]


def _saved(number: int, *, version: int = 1) -> Saved:
    made = inside.note(number)
    return Saved(key=made.key, version=version, title=made.title)


def test_verify_counts_every_confirmed_save_the_library_cannot_read(tmp_path: Path) -> None:
    """Durability A must count missing confirmed saves (the load test plan's rule A): one never
    stored, one whose newer version is lost, and one deleted since, which the library no longer
    reads."""
    _ = _inside(tmp_path, "seed", "0", "4")
    _ = _inside(tmp_path, "lose", inside.seeded_key(3))
    asked = [_saved(1), _saved(7), _saved(2, version=2), _saved(3)]
    [checked] = _inside(tmp_path, "verify", str(tmp_path), pack(asked))
    assert checked == {
        "store_found": True,
        "checked": 4,
        "missing": [inside.seeded_key(7), inside.seeded_key(2), inside.seeded_key(3)],
    }


def test_whole_reads_a_seeded_store_and_finds_none_in_an_empty_folder(tmp_path: Path) -> None:
    _ = _inside(tmp_path, "seed", "0", "2")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _inside(tmp_path, "whole", str(tmp_path)) == [
        {"store_found": True, "integrity": "ok", "opens": True}
    ]
    assert _inside(tmp_path, "whole", str(empty)) == [
        {"store_found": False, "integrity": "no store", "opens": False}
    ]


def test_the_driver_reads_the_notes_the_seeder_saved(tmp_path: Path) -> None:
    """The driver reads seeded notes by key and expects their text, so the note it invents must be
    the one the seeder, in another process, saved."""
    _ = _inside(tmp_path, "seed", "40", "3")
    with Library().session(tmp_path) as session:
        stored = get(session, "note", key="research:load-0000042", workspace=SHARED)
    made = inside.note(42)
    assert stored is not None
    assert (stored["title"], stored["text"]) == (made.title, made.text)


def test_count_tells_seeded_notes_from_those_a_load_saved(tmp_path: Path) -> None:
    """Seeding resumes from the seeded count, so a load's saves must not be counted as seeded."""
    _ = _inside(tmp_path, "seed", "0", "3")
    library = Library()
    saved = inside.note(5, key="idea:normal-10-3-0000-00001")
    with library.session(tmp_path) as session, write(session):
        _ = put_record(
            session,
            RecordInput.model_validate(saved.arguments(), strict=False),
            collections=library.collections,
            request_key="a-load",
        ).unwrap()
    assert _inside(tmp_path, "count") == [{"notes": 4, "seeded": 3}]


def test_the_run_counts_reads_and_tidies_only_its_own_workspace(tmp_path: Path) -> None:
    """The harness writes into the shared workspace alone, so the same keys in another one must not
    fill the seeded range, stand in for a lost save or be deleted: they only count as notes."""
    _ = _inside(tmp_path, "seed", "0", "3")
    _ = _inside(tmp_path, "bind", "idea:loadtest-bind-abc", "word")
    library = Library()
    with library.session(tmp_path) as session, write(session):
        for key in (inside.seeded_key(1), inside.seeded_key(5), "idea:loadtest-bind-abc"):
            _ = put_record(
                session,
                RecordInput.model_validate(inside.note(5, key=key).arguments(), strict=False),
                collections=library.collections,
                request_key=f"team-{key}",
                workspace="team",
            ).unwrap()
    assert _inside(tmp_path, "count") == [{"notes": 7, "seeded": 3}]
    [checked] = _inside(tmp_path, "verify", str(tmp_path), pack([_saved(1), _saved(5)]))
    assert checked == {"store_found": True, "checked": 2, "missing": [inside.seeded_key(5)]}
    assert _inside(tmp_path, "tidy", pack_keys(["idea:loadtest-bind-abc"])) == [{"deleted": 1}]
    with library.session(tmp_path) as session:
        assert get(session, "note", key="idea:loadtest-bind-abc", workspace="team") is not None
        assert get(session, "note", key="idea:loadtest-bind-abc", workspace=SHARED) is None


def test_the_timed_read_and_the_address_check_ask_for_the_shared_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another workspace may hold the same keys, so both reads the run sends over the address
    name the shared one, where the run seeds and saves."""
    asked: list[object] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append(json.loads(request.content)["params"]["arguments"].get("workspace"))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    drive = Drive(
        "http://library", ["token"], 10, Pace.NONSTOP, 0.05, mix={"read": 1},
        transport=httpx.MockTransport(answer),
    )  # fmt: skip
    asyncio.run(drive.run())
    assert asked
    assert set(asked) == {SHARED}

    class Sent(Exception):
        pass

    def call_once(_: str, __: str, *, tool: str, arguments: dict[str, object]) -> None:
        asked.append((tool, arguments.get("workspace")))
        raise Sent

    monkeypatch.setattr(scenarios, "inside", lambda *_: [{"token": "t"}])
    monkeypatch.setattr(scenarios, "wait_until_healthy", lambda _: None)
    monkeypatch.setattr(scenarios, "call_once", call_once)
    target = RemoteTarget(
        "https://library.example", exec_command="true", image="i", kill_command=None,
        restart_command=None, new_disk_command=None,
    )  # fmt: skip
    with pytest.raises(Sent):
        _ = scenarios.tokens(target, 1, run_id="r", owned=[])
    assert asked[-1] == ("read", SHARED)


def test_percentile_is_the_nearest_rank() -> None:
    values = [float(number) for number in range(1, 21)]
    assert percentile(values, 0.95) == 19.0
    assert percentile(values, 0.5) == 10.0
    assert percentile([], 0.95) is None


def _save(key: str, *, began: float, ended: float) -> Call:
    return Call("save", began, ended - began, None, Saved(key=key, version=1, title=key))


def test_b_measures_missing_saves_back_from_the_kill_and_counts_holes() -> None:
    confirmed = [
        _save("idea:a", began=0.0, ended=1.0),
        _save("idea:b", began=0.5, ended=2.0),
        _save("idea:c", began=2.5, ended=3.0),
        _save("idea:d", began=3.0, ended=4.5),
    ]
    assert missing_seconds(confirmed, {"idea:c", "idea:d"}, killed_at=5.0) == 2.0
    assert missing_seconds(confirmed, set(), killed_at=5.0) is None
    assert holes(confirmed, {"idea:c", "idea:d"}) == 0
    assert holes(confirmed, {"idea:a", "idea:d"}) == 1


SAMPLE = {
    "cpu_usec": 0,
    "memory_current": 200_000_000,
    "disk_read_bytes": 0,
    "disk_written_bytes": 0,
    "net_received_bytes": 0,
    "net_sent_bytes": 0,
    "store_bytes": 1000,
}


def test_usage_shows_an_unreadable_counter_as_unknown_never_zero() -> None:
    """Also: a sample received before the load began, such as at an idle server, is not counted."""
    samples: list[Mapping[str, object]] = [
        SAMPLE | {"at": 0.0, "received": 999.0, "memory_current": 900_000_000},
        SAMPLE | {"at": 1.0, "received": 1000.0, "disk_read_bytes": None},
        SAMPLE
        | {"at": 2.0, "received": 1001.0, "cpu_usec": 500_000, "memory_current": 300_000_000},
        SAMPLE | {"at": 3.0, "received": 1002.0, "cpu_usec": 1_500_000, "disk_read_bytes": None},
    ]
    used, why = usage(samples, start=1000.0, seconds=2, exit_code=0)
    assert why is None
    assert used is not None
    assert (used.disk_read_bytes, used.memory_peak_bytes) == (None, 300_000_000)
    assert (used.processors_used_mean, used.processors_used_peak) == (0.75, 1.0)


def test_usage_is_not_shown_when_the_sampler_failed_or_fell_short() -> None:
    samples = [SAMPLE | {"at": 0.0, "received": 5.0}, SAMPLE | {"at": 10.0, "received": 15.0}]
    assert usage(samples, start=5.0, seconds=30, exit_code=0) == (
        None,
        "the samples covered 10 s of the load's 30 s",
    )
    assert usage(samples, start=5.0, seconds=10, exit_code=137) == (
        None,
        "the sampler stopped with exit code 137",
    )


def _answering(seconds: float, body: Mapping[str, object]) -> httpx.MockTransport:
    async def answer(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(seconds)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": body})

    return httpx.MockTransport(answer)


def test_a_person_who_falls_behind_skips_turns_and_a_slow_call_fails_at_its_deadline() -> None:
    """At a normal pace a late person does not burst to catch up; a call past its deadline fails."""
    found = {"structuredContent": {"mode": "local", "hits": []}}
    behind = Drive(
        "http://library", ["token"], 10, Pace.NORMAL, 1.0, every=0.1,
        transport=_answering(0.25, found),
    )  # fmt: skip
    asyncio.run(behind.run())
    assert behind.skipped >= 2
    slow = Drive(
        "http://library", ["token"], 10, Pace.NONSTOP, 0.2, deadline=0.1,
        transport=_answering(0.5, found),
    )  # fmt: skip
    asyncio.run(slow.run())
    assert {call.failure for call in slow.calls} == {"deadline"}


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("search", {"structuredContent": {"mode": "local"}}),
        ("search", {"structuredContent": {"mode": "keyword", "hits": []}}),
        ("read", {"structuredContent": {"key": "research:load-0000001", "version": 1}}),
    ],
)
def test_an_answer_that_is_not_what_the_tool_promises_is_a_failed_call(
    kind: str, body: dict[str, object]
) -> None:
    """A search with no hits list or in another mode than asked, or a read of another note."""
    drive = Drive(
        "http://library", ["token"], 1, Pace.NONSTOP, 0.05, mix={kind: 1},
        transport=_answering(0, body),
    )  # fmt: skip
    asyncio.run(drive.run())
    assert drive.calls
    assert {call.failure for call in drive.calls} == {"bad_answer"}


FACTS = Facts(
    version="0.6.0",
    driver_commit="abc",
    date="2026-12-31",
    command="python -m tools.loadtest remote",
    platform="railway",
    image="ghcr.io/example/lazar-library@sha256:0",
    image_id=None,
    server={"processor_limit": 8.0, "memory_limit_bytes": 8 * 1024**3, "processor_model": "x"},
    processors_given=None,
    memory_given=None,
    client={"processor_model": "y", "processors": 4, "memory_bytes": 8e9, "system": "Linux"},
    same_computer=False,
    cost_usd=None,
)
LOAD = Load(
    notes=100_000,
    seeded=100_000,
    callers=200,
    pace="normal",
    mode="local",
    seconds=60,
    calls_per_second=20,
    late=0,
    skipped=0,
    kinds={
        "search": Times(calls=720, failed=0, typical=0.05, p95=0.1, slowest=0.9),
        "save": Times(calls=120, failed=0, typical=0.04, p95=0.2, slowest=0.4),
    },
    failures={},
    usage=None,
    usage_missing="the sampler stopped with exit code 1",
    client_processor_seconds=5,
)
SLOW_SEARCH = {"search": Times(calls=720, failed=0, typical=0.05, p95=0.73, slowest=0.9)}


def _results(**changes: object) -> Results:
    made = Results(facts=FACTS, strict=False, durability_asked=False, complete=True, loads=[LOAD])
    return made.model_copy(update=changes)


def test_the_page_names_a_missed_speed_target_with_its_number() -> None:
    slow = LOAD.model_copy(update={"kinds": LOAD.kinds | SLOW_SEARCH})
    written = page([_results(loads=[slow])])
    assert "| 95 of 100 searches within 0.5 s | missed: 95th percentile 0.730 s |" in written
    assert "| 95 of 100 saves within 1 s | met: 95th percentile 0.200 s |" in written
    assert "A, same-disk restart after a kill under load: not measured." in written
    assert "not measured (the sampler stopped with exit code 1)" in written


def test_the_target_is_judged_only_on_railway_with_the_limits_the_server_measured() -> None:
    """The target applies to 8 processors and 8 GB on Railway, as the server read its limits."""
    small = FACTS.model_copy(update={"server": FACTS.server | {"processor_limit": 2.0}})
    docker = FACTS.model_copy(update={"platform": "docker"})
    assert "Not judged: its server had 2 processors, not 8." in page([_results(facts=small)])
    assert "Not judged: it ran on docker, not railway." in page([_results(facts=docker)])
    fewer = LOAD.model_copy(update={"notes": 99_000, "seeded": 99_000})
    # One note an earlier load saved makes it another store than the target's.
    mixed = LOAD.model_copy(update={"notes": 100_001, "seeded": 100_000})
    for other in (fewer, mixed):
        assert "| 95 of 100 searches within 0.5 s | not measured |" in page(
            [_results(loads=[other])]
        )
    assert "| 95 of 100 searches within 0.5 s | met: 95th percentile 0.100 s |" in page(
        [_results(loads=[LOAD])]
    )


def test_a_durability_run_over_another_store_is_not_judged_against_the_target() -> None:
    """A belongs to the target only over the target's 100,000 notes; elsewhere it is shown apart."""
    elsewhere = _a(kill="during a save", store="whole", all_checked=True, lost=False)
    elsewhere = elsewhere.model_copy(update={"notes": 102_000})
    written = page([_results(durability_a=elsewhere)])
    assert (
        "| No confirmed save missing after a restart | not measured over 100,000 notes: "
        + "A ran over 102,000 |"
    ) in written
    assert "A, same-disk restart after a kill under load, over 102,000 notes: " in written
    target = page([_results(durability_a=elsewhere.model_copy(update={"notes": 100_000}))])
    assert "| No confirmed save missing after a restart | met: 0 of 6 missing |" in target


def test_a_run_that_may_not_be_published_is_written_only_as_a_diagnostic() -> None:
    unfinished = _results(complete=False)
    with pytest.raises(ValueError, match="did not finish"):
        _ = page([unfinished])
    written = page([unfinished], diagnostic=True)
    assert written.startswith(DIAGNOSTIC)
    assert "- the run did not finish every part it was asked for" in written


def test_strict_runs_bar_any_failed_call() -> None:
    failed = LOAD.model_copy(update={"failures": {"ReadError": 2}})
    assert broken(_results(strict=True, loads=[failed])) == ["200 callers, normal: 2 calls failed"]
    assert broken(_results(strict=False, loads=[failed])) == []


STORES = {
    "whole": Store(found=True, integrity="ok", opens=True, checked=0, missing=[]),
    "absent": Store(found=False, integrity="no store", opens=False, checked=0, missing=[]),
    "torn": Store(found=True, integrity="database disk image is malformed", opens=True, checked=0,
                  missing=[]),
    "unopened": Store(found=True, integrity="ok", opens=False, checked=0, missing=[]),
}  # fmt: skip
KILL = Kill(
    calls_open=3, saves_open=1, replies_lost=1, confirmed_before=4, confirmed_across=0,
    open_saves_found=0, went_down=True, replaced=True, disk="same", held_write=True,
)  # fmt: skip
KILLS: dict[str, dict[str, object]] = {
    "during a save": {},
    "before any confirmed save": {"confirmed_before": 0},
    "a kill that did nothing": {"went_down": False, "replaced": False},
    "down but not replaced": {"replaced": False},
    "replaced but never seen down": {"went_down": False},
    "back on the other disk": {"disk": "swapped"},
    "a kill that missed the held save": {"held_write": False},
}
"""How each kill went, apart from the disk the server came back on: A's own `same`, B's own
`new`, or, swapped, the other one's."""


def _kill(case: str, *, disk: str) -> Kill:
    changes = KILLS[case]
    swapped = {"same": "new", "new": "same"}[disk]
    return KILL.model_copy(update={**changes, "disk": swapped if "disk" in changes else disk})


REPLACED = Replaced(
    same_address=True, held_off=True, fresh=True, owned=True, standby=True, restored=True
)
REPLACEMENTS = {
    "seen": REPLACED,
    "another deployment reached after the move": REPLACED.model_copy(
        update={"same_address": False}
    ),
    "the old server started again": REPLACED.model_copy(update={"held_off": False}),
    "not known whether the old server started again": REPLACED.model_copy(
        update={"held_off": None}
    ),
    "the old disk again": REPLACED.model_copy(update={"fresh": False}),
    "a disk without the mark": REPLACED.model_copy(update={"owned": False}),
    "a server already serving there": REPLACED.model_copy(update={"standby": False}),
    "the restore failed": REPLACED.model_copy(update={"restored": False}),
}  # fmt: skip
"""How B's new disk was made, each bad fact alone."""


PROBES = {
    "held": Probe(began=5, asked=2, held=["idea:b-0000-00001", "idea:b-0000-00002"], failed=None),
    "none held": Probe(began=5, asked=2, held=[], failed=None),
    "failed": Probe(began=5, asked=2, held=[], failed="exit code 1"),
}
CONFIRMED = 6
FLAGS = (True, False)


def _a(*, kill: str, store: str, all_checked: bool, lost: bool) -> DurabilityA:
    return DurabilityA(
        notes=100_000,
        seeded=100_000,
        kill=_kill(kill, disk="same"),
        confirmed=CONFIRMED,
        confirmed_after_restart=1,
        store=STORES[store].model_copy(
            update={
                "checked": CONFIRMED if all_checked else CONFIRMED - 1,
                "missing": ["idea:a-0000-00001"] if lost else [],
            }
        ),
        seconds_kill_to_healthy=3,
        failed_after_restart=0,
    )


def _b(
    *,
    kill: str,
    replaced: str,
    probe: str,
    store: str,
    all_checked: bool,
    held_lost: bool,
    later_lost: bool,
) -> DurabilityB:
    held = PROBES[probe].held
    missing = (["idea:b-0000-00002"] if held_lost else []) + (
        ["idea:b-0000-00006"] if later_lost else []
    )
    # As `after_the_move` leaves them: a refused disk's kill and store are never looked at.
    refused = replaced != "seen"
    return DurabilityB(
        kill=None if refused else _kill(kill, disk="new"),
        replaced=REPLACEMENTS[replaced],
        killed_at=12,
        probe=PROBES[probe],
        confirmed=CONFIRMED,
        store=None
        if refused
        else STORES[store].model_copy(
            update={"checked": CONFIRMED if all_checked else 0, "missing": missing}
        ),
        missing_probe_held=sorted(set(missing) & set(held)),
        missing_seconds_before_kill=None,
        missing_across=0,
        holes=0,
        restore_seconds=4,
    )


class ACase(TypedDict):
    kill: str
    store: str
    all_checked: bool
    lost: bool


class BCase(TypedDict):
    kill: str
    replaced: str
    probe: str
    store: str
    all_checked: bool
    held_lost: bool
    later_lost: bool


A_CASES: list[ACase] = [
    {"kill": kill, "store": store, "all_checked": all_checked, "lost": lost}
    for kill, store, all_checked, lost in itertools.product(KILLS, STORES, FLAGS, FLAGS)
]
B_CASES: list[BCase] = [
    {"kill": kill, "replaced": replaced, "probe": probe, "store": store,
     "all_checked": all_checked, "held_lost": held_lost, "later_lost": later_lost}
    for kill, replaced, probe, store, all_checked, held_lost, later_lost in itertools.product(
        KILLS, REPLACEMENTS, PROBES, STORES, FLAGS, FLAGS, FLAGS
    )
]  # fmt: skip


def _a_safe(case: ACase | None) -> bool:
    if case is None:
        return True
    return (
        case["kill"] == "during a save"
        and case["store"] == "whole"
        and case["all_checked"]
        and not case["lost"]
    )


def _b_safe(case: BCase | None) -> bool:
    """A save lost after the backup's earlier restore is B's measured gap, never a reason."""
    if case is None:
        return True
    return (
        case["kill"] == "during a save"
        and case["replaced"] == "seen"
        and case["probe"] == "held"
        and case["store"] == "whole"
        and case["all_checked"]
        and not case["held_lost"]
    )


def test_every_combination_of_durability_outcomes_is_published_only_when_safe() -> None:
    """Formal verification, bounded check. Rule (the load test plan: publish nothing when A misses
    a save or B's store is damaged or lacks saves the backup had): a run is published only when it
    finished, and each durability test asked for ran with a kill that counts (after confirmed ones,
    a holding marker from a real test save before it was sent, the server seen down within the
    hold window, no commit marker, and the save not found in the store checked afterwards, in B
    the restored copy; what stopped the save is not among these outcomes), that took the server
    down and brought it back as a new process on the right disk (A's own, B's new one, seen made empty from the backup
    with the old server held down), its store whole and every confirmed save looked up; A lost no
    confirmed save, and B's backup was shown to hold confirmed saves, none of which the restore
    lacks. Every case: finished or not, durability asked or not, and each of A's and B's outcomes,
    or neither run."""
    tried = 0
    a_built = [(None, None), *((case, _a(**case)) for case in A_CASES)]
    b_built = [(None, None), *((case, _b(**case)) for case in B_CASES)]
    for complete, asked, (a_case, a), (b_case, b) in itertools.product(
        FLAGS, FLAGS, a_built, b_built
    ):
        ran = not asked or (a_case is not None and b_case is not None)
        expected = complete and ran and _a_safe(a_case) and _b_safe(b_case)
        results = Results(
            facts=FACTS,
            strict=False,
            durability_asked=asked,
            complete=complete,
            durability_a=a,
            durability_b=b,
        )
        assert (broken(results) == []) is expected, (complete, asked, a_case, b_case)
        tried += 1
    assert tried == 2 * 2 * (1 + len(A_CASES)) * (1 + len(B_CASES)) == 2_430_404


def test_each_published_crash_result_claims_only_the_kill_and_says_what_it_cannot_tell() -> None:
    """The captain chose to keep both crash results and state their limit beside each: the label
    names only a kill under load, and the limit says the save reported holding before the kill was
    sent, which cannot be told apart from the save alone being killed outright just before it."""
    a = _a(kill="during a save", store="whole", all_checked=True, lost=False)
    b = _b(
        kill="during a save", replaced="seen", probe="held", store="whole",
        all_checked=True, held_lost=False, later_lost=False,
    )  # fmt: skip
    written = page([_results(durability_asked=True, durability_a=a, durability_b=b)])
    limit = (
        "The kill was sent after a test save reported holding the store's write. The test cannot "
        + "establish what stopped that save: the server's kill, or the save alone being killed "
        + "outright in the moment before the server died."
    )
    openings = (
        "A, same-disk restart after a kill under load, over 100,000 notes: 0 of 6 confirmed saves",
        "B, restore from backup onto an empty disk after a kill under load: the restored store",
    )
    results = [line for line in written.splitlines() if line.startswith(("A, ", "B, "))]
    assert len(results) == 2, results
    for line, opening in zip(results, openings, strict=True):
        assert line.startswith(opening), line
        assert line.endswith(limit), line


def test_the_page_shows_the_command_without_addresses_host_commands_or_folders() -> None:
    """The results page is public, so the command it names keeps only what anyone may read."""
    command = [
        "remote", "--url", "https://library.example.com", "--exec=railway ssh --service x --",
        "--kill-command", "railway redeploy", "--disposable-id=abc123def456",
        "--image", "ghcr.io/example/lazar-library:0.6.0", "--out", "/home/someone/run.json",
    ]  # fmt: skip
    assert shown(command) == (
        "python -m tools.loadtest remote --url '<url>' '--exec=<exec command>' "
        + "--kill-command '<kill command>' '--disposable-id=<disposable id>' "
        + "--image ghcr.io/example/lazar-library:0.6.0 --out run.json"
    )


def _failing(error: Exception | None, status: int = 500) -> httpx.MockTransport:
    async def answer(_: httpx.Request) -> httpx.Response:
        if error is not None:
            raise error
        return httpx.Response(status)

    return httpx.MockTransport(answer)


@pytest.mark.parametrize(
    ("error", "cut"),
    [
        (httpx.RemoteProtocolError("Server disconnected without sending a response."), True),
        (httpx.ReadError("Connection reset by peer"), True),
        (httpx.ConnectError("Connection refused"), False),
        (None, False),
    ],
)
def test_only_a_connection_broken_under_a_save_counts_as_cut_by_a_kill(
    error: Exception | None, *, cut: bool
) -> None:
    """A call counts as cut by the kill only when a save's connection broke with no answer; a refused
    connection never reached the server, and an error it sent back is an answer."""
    drive = Drive(
        "http://library", ["token"], 1, Pace.NONSTOP, 0.05, mix={"save": 1},
        transport=_failing(error),
    )  # fmt: skip
    asyncio.run(drive.run())
    assert drive.calls
    assert {call.cut for call in drive.calls} == {cut}


def test_tidy_deletes_the_notes_the_run_saved_alone(tmp_path: Path) -> None:
    """Each load starts with no note an earlier load saved, and a note the run did not make stays,
    even under a key like the run's own: then a count over a store with one says so, and the
    target is not judged on it."""
    _ = _inside(tmp_path, "seed", "0", "3")
    _ = _inside(tmp_path, "bind", "idea:loadtest-bind-abc", "word")
    library = Library()
    kept = inside.note(7, key="idea:loadtest-kept-by-someone")
    with library.session(tmp_path) as session, write(session):
        _ = put_record(
            session,
            RecordInput.model_validate(kept.arguments(), strict=False),
            collections=library.collections,
            request_key="kept-by-someone",
        ).unwrap()
    assert _inside(tmp_path, "count") == [{"notes": 5, "seeded": 3}]
    owned = ["idea:loadtest-bind-abc", "idea:loadtest-never-saved"]
    assert _inside(tmp_path, "tidy", pack_keys(owned)) == [{"deleted": 1}]
    assert _inside(tmp_path, "count") == [{"notes": 4, "seeded": 3}]
    with Library().session(tmp_path) as session:
        assert get(session, "note", key="idea:loadtest-kept-by-someone") is not None
        assert get(session, "note", key=inside.seeded_key(2)) is not None


def test_a_token_is_made_only_for_a_name_no_one_holds(tmp_path: Path) -> None:
    """The run makes its own callers and never replaces a token someone already holds."""
    made = _inside(tmp_path, "callers", "loadtest-abc", "1")
    with pytest.raises(subprocess.CalledProcessError):
        _ = _inside(tmp_path, "callers", "loadtest-abc", "1")
    file = beside(tmp_path, Library().db_file)
    assert holder(file, str(made[0]["token"])) == "loadtest-abc-0000"


HELD = Hold(
    key="k", ends=40.0, said=[{"holding": "k", "pid": 41, "received": 1.5}], live_at_kill=True
)
"""As the real reader hands lines on: each with when it was received."""


@pytest.mark.parametrize(
    ("hold", "down", "kept", "held"),
    [
        (HELD, 12.0, False, True),
        (HELD.model_copy(update={"live_at_kill": False}), 12.0, False, False),
        (HELD.model_copy(update={"said": [], "live_at_kill": False}), 12.0, False, False),
        (HELD.model_copy(update={"said": [{"holding": "other", "received": 1.5}]}), 12.0, False,
         False),
        (HELD.model_copy(update={"said": [*HELD.said, {"committed": "k", "received": 39.0}]}),
         12.0, False, False),
        (HELD, 41.0, False, False),
        (HELD, None, False, False),
        (HELD, 12.0, True, False),
    ],
    ids=["holding marker, server down within the hold", "its connection ended before the kill was sent",
         "its hold was late or never came", "another save's hold",
         "it reported committing", "the server died after the hold could end",
         "the server was never seen down", "its save was in the store afterwards"],
)  # fmt: skip
def test_a_kill_counts_only_on_the_test_saves_holding_evidence(
    hold: Hold, down: float | None, *, kept: bool, held: bool
) -> None:
    """The kill counts only on what is observed: a holding marker before it was sent, the server
    down within the hold window, no commit marker, and the save not in the store checked after;
    how its connection ended counts for nothing."""
    assert hold.qualifies(down=down, kept=kept) is held


@pytest.mark.parametrize(
    ("url", "origin", "same"),
    [
        ("https://library.up.railway.app", "library.up.railway.app", True),
        ("https://library.up.railway.app:443", "library.up.railway.app", True),
        ("https://other.up.railway.app", "library.up.railway.app", False),
        ("http://127.0.0.1:8123", "127.0.0.1:8123", True),
        ("http://127.0.0.1:8124", "127.0.0.1:8123", False),
    ],
)
def test_tokens_go_only_to_the_address_the_deployment_gives_itself(
    url: str, origin: str, *, same: bool
) -> None:
    assert same_origin(url, origin) is same


@pytest.mark.parametrize(
    ("store", "found_mark", "mark", "fresh", "owned"),
    [
        (True, "", "", False, True),
        (False, "", "loadtest-run-mark", True, False),
        (False, "someone-elses-mark", "loadtest-run-mark", True, False),
    ],
    ids=["a store already there", "an empty disk without the mark", "an empty disk marked by another"],
)  # fmt: skip
def test_b_restores_nothing_onto_a_disk_that_is_not_the_new_one_it_was_given(
    tmp_path: Path, *, store: bool, found_mark: str, mark: str, fresh: bool, owned: bool
) -> None:
    """B restores only onto a new disk: one that holds a store is the old one, reused, and an empty
    one without the run's mark may be anyone's. Neither is restored over, nor is a store left on
    it. The `lazar-library` here has no backup set up, so a restore it tried would fail loudly."""
    if store:
        _ = _inside(tmp_path, "seed", "0", "1")
    if found_mark:
        _ = (tmp_path / ".loadtest-disposable").write_text(found_mark)
    before = sorted(path.name for path in tmp_path.iterdir())
    [found] = _inside(tmp_path, "recover", str(tmp_path), mark)
    assert (found["fresh"], found["owned"], found["restored"]) == (fresh, owned, False)
    assert sorted(path.name for path in tmp_path.iterdir()) == before


@pytest.mark.parametrize(
    ("notes", "after"),
    [((10_000, 100_000, 1_000_000), 100_000), ((1_000_000, 10_000), 1_000_000), ((50,), 50)],
)
def test_durability_a_runs_over_the_target_store_when_the_run_has_one(
    notes: tuple[int, ...], after: int
) -> None:
    """A's target row is over 100,000 notes, so A runs there before a larger size is seeded."""
    assert durability_a_after(notes) == after


def test_the_command_line_takes_no_abbreviation_the_page_would_not_hide() -> None:
    """`shown` hides options by their whole names, so a shortened one must be refused."""
    with pytest.raises(SystemExit):
        _ = parse_arguments(["remote", "--ur", "https://library.example.com", "--exec", "x",
                        "--disposable-id", "abcdefgh", "--image", "i", "--out", "r.json"])  # fmt: skip


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://library.example.com", True),
        ("http://127.0.0.1:8123", True),
        ("http://library.example.com", False),
    ],
)
def test_tokens_go_to_another_computer_only_over_https(url: str, *, allowed: bool) -> None:
    given = {"url": url, "exec_command": "x", "disposable_id": "abcdefgh", "image": "i"}
    if allowed:
        _ = RemoteOptions.model_validate(given)
    else:
        with pytest.raises(ValidationError, match="https"):
            _ = RemoteOptions.model_validate(given)


def test_a_held_save_holds_the_stores_write_and_is_not_kept_when_killed(tmp_path: Path) -> None:
    """The kill's evidence: while the test save says it holds, no other save can write, the end of
    the session it was started in does not end it, and a kill then leaves no trace of it."""
    _ = _inside(tmp_path, "seed", "0", "1")
    holder = subprocess.Popen(  # noqa: S603  # This interpreter and the script beside the test.
        [sys.executable, str(INSIDE), "hold", "idea:loadtest-held-test", "30"],
        stdout=subprocess.PIPE,
        env={**os.environ, "LAZAR_LIBRARY_DATA_DIR": str(tmp_path)},
        start_new_session=True,
    )
    assert holder.stdout is not None
    said: dict[str, object] = json.loads(holder.stdout.readline())
    assert said["holding"] == "idea:loadtest-held-test"
    pid = int(str(said["pid"]))
    store = next(tmp_path.glob("**/library.sqlite3"))
    # A remote session's cleanup: every process of the session it came in is hung up and
    # terminated, and the hold too, for good measure.
    for ending in (signal.SIGHUP, signal.SIGTERM):
        os.killpg(holder.pid, ending)
        os.kill(pid, ending)
    assert holder.wait(timeout=10) != 0
    # Still held a second later: the hold lasts, and the kill need not race its commit.
    time.sleep(1)
    with (
        sqlite3.connect(store, timeout=0, isolation_level=None) as other,
        pytest.raises(sqlite3.OperationalError, match="locked"),
    ):
        _ = other.execute("BEGIN IMMEDIATE")
    os.kill(pid, signal.SIGKILL)
    assert _wait_gone(pid)
    assert _inside(tmp_path, "count") == [{"notes": 1, "seeded": 1}]


def _wait_gone(pid: int) -> bool:
    """Whether a process that is not this one's child is gone within 10 seconds."""
    until = time.monotonic() + 10
    while time.monotonic() < until:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize(
    ("hold", "now", "ended", "live"),
    [
        (HELD, 39.0, False, True),
        (HELD, 40.0, False, False),
        (HELD.model_copy(update={"said": [*HELD.said, {"committed": "k", "received": 2.0}]}),
         3.0, False, False),
        (HELD, 3.0, True, False),
        (HELD.model_copy(update={"said": []}), 3.0, False, False),
    ],
    ids=["holding, with time left", "its hold could have ended", "it said it committed",
         "its command ended", "it never said it held"],
)  # fmt: skip
def test_a_kill_is_sent_only_while_the_hold_can_still_be_holding(
    hold: Hold, now: float, *, ended: bool, live: bool
) -> None:
    """A holding line that arrives late, buffered on the way, is no sign the save still holds."""
    assert hold.live(now=now, ended=ended) is live


class _Beside(RemoteTarget):
    """A server's surroundings on this computer, with no server: programs run here on `disk`,
    nothing answers at its address, and its kill is `ending`, sent to the test save alone. It
    checks the kill's gate and judgement, not a real server's end."""

    def __init__(self, disk: Path, killed: Killed, *, ending: str, before: str = "") -> None:
        runs = f"env PATH={Path(sys.executable).parent}:{os.environ['PATH']} "
        super().__init__(
            "http://127.0.0.1:9",
            exec_command=f"{before}{runs}LAZAR_LIBRARY_DATA_DIR={disk}",
            image="i",
            kill_command=None,
            restart_command=None,
            new_disk_command=None,
        )
        self.killed: Killed = killed
        self.ending: str = ending
        self.kills: int = 0

    @override
    def kill(self) -> None:
        self.kills += 1
        assert self.killed.hold is not None
        pid = next(int(str(line["pid"])) for line in self.killed.hold.said if "pid" in line)
        if self.ending == "killed":
            # What the server's end does to it.
            os.kill(pid, signal.SIGKILL)
        else:
            # Its session is ended, and the server then stops with the test save still going.
            os.kill(pid, signal.SIGHUP)
            os.kill(pid, signal.SIGTERM)


@pytest.mark.parametrize(
    ("ending", "before", "counts"),
    [
        ("killed", "", True),
        ("session", "", False),
        ("killed", "sh -c 'exit 0' sh ", None),
        ("killed", "sh -c 'sleep 7; exec \"$@\"' sh ", None),
        ("killed", "sh -c '\"$@\" | { sleep 5; cat; }' sh ", None),
    ],
    ids=["killed outright while it held", "its session ended, and it went on to commit",
         "its hold never came", "its hold came late",
         "its holding line arrived after the hold could end"],
)  # fmt: skip
def test_the_kill_is_sent_and_counts_only_while_the_real_test_save_holds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ending: str,
    before: str,
    counts: bool | None,
) -> None:
    """Through the real reader and the kill's own gate, with a stand-in whose kill ends the held
    save outright rather than a server: the kill counts when the save was holding and then left no
    commit marker and nothing in the store, not when only its session ends and it goes on to
    commit. A save that never holds, holds late, or whose holding
    line arrives after its hold could end gets no kill, and the drill raises before anything is
    restarted or moved."""
    _ = _inside(tmp_path, "seed", "0", "1")
    monkeypatch.setattr(scenarios, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(scenarios, "HOLD_SECONDS", 3.0)
    monkeypatch.setattr(scenarios, "SAMPLER_SECONDS", 6.0)
    killed = Killed()
    target = _Beside(tmp_path, killed, ending=ending, before=before)
    drive = Drive(target.url, [], 0, Pace.NONSTOP, 1, label="a", mix={"save": 1})
    drive.began = time.monotonic()
    drive.in_flight["save"] = 1
    if counts is None:
        with pytest.raises(NotKilled):
            asyncio.run(kill_during_a_hold(target, drive, killed=killed))
        assert target.kills == 0
        return
    asyncio.run(kill_during_a_hold(target, drive, killed=killed))
    assert target.kills == 1
    assert held_write(target, killed) is counts


@pytest.mark.parametrize(
    ("held_off", "origin", "store", "asked"),
    [
        ("false", "127.0.0.1:8123", False, False),
        (None, "127.0.0.1:8123", False, False),
        ("true", "127.0.0.1:9999", False, False),
        ("true", "127.0.0.1:9999", True, False),
        ("true", "127.0.0.1:8123", True, True),
    ],
    ids=["the old server started again", "not known whether it did",
         "another deployment, empty", "another deployment with a store",
         "the old disk again, with its store"],
)  # fmt: skip
def test_b_writes_and_opens_nothing_on_a_disk_it_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    held_off: str | None,
    origin: str,
    store: bool,
    asked: bool,
) -> None:
    """B restores only with the old server held off, at the run's own deployment, onto a new
    disk, and opens no store on a disk it refused. Every disk carries the run's mark, so only
    where both are known is it asked whether it may be restored onto, which reads the mark; this
    library has no backup set up, so a restore would fail loudly."""
    disk = tmp_path / "disk"
    disk.mkdir()
    if store:
        _ = _inside(disk, "seed", "0", "1")
    _ = (disk / ".loadtest-disposable").write_text("loadtest-run-mark")
    before = {path.name: path.read_bytes() for path in disk.rglob("*") if path.is_file()}
    monkeypatch.setattr(scenarios, "DATA_DIR", str(disk))
    runs = f"env PATH={Path(sys.executable).parent}:{os.environ['PATH']} "
    target = RemoteTarget(
        "http://127.0.0.1:8123",
        exec_command=f"{runs}LAZAR_LIBRARY_DATA_DIR={disk} LOADTEST_ORIGIN={origin}",
        image="i",
        kill_command="true",
        restart_command=None,
        new_disk_command="true",
        held_off_command=held_off,
    )
    drive = Drive(target.url, [], 0, Pace.NONSTOP, 1, label="b", mix={"save": 1})
    moved = after_the_move(
        target, drive=drive, killed=Killed(), mark="m", disposable="loadtest-run-mark"
    )
    assert (moved.replaced.restored, moved.kill, moved.store) == (False, None, None)
    assert moved.replaced.owned is asked
    assert {path.name: path.read_bytes() for path in disk.rglob("*") if path.is_file()} == before


def test_a_b_result_never_has_a_store_it_did_not_look_at_or_one_a_refused_disk_gave() -> None:
    """A run whose new disk was seen made cleanly must carry its kill and store, or it would be
    published unchecked; a refused disk carries neither."""
    seen = _b(kill="during a save", replaced="seen", probe="held", store="whole",
              all_checked=True, held_lost=False, later_lost=False)  # fmt: skip
    with pytest.raises(ValidationError, match="exactly when"):
        _ = DurabilityB.model_validate(seen.model_dump() | {"store": None})
    with pytest.raises(ValidationError, match="exactly when"):
        _ = DurabilityB.model_validate(
            seen.model_dump() | {"replaced": REPLACEMENTS["the restore failed"].model_dump()}
        )


def test_a_drill_that_sent_no_kill_is_not_published_and_says_why() -> None:
    reason = "durability A: the test save did not hold when the kill was due (exit code 0)"
    results = Results(
        facts=FACTS, strict=False, durability_asked=True, complete=True, unmeasured=[reason]
    )
    assert reason in broken(results)


def test_a_save_whose_answer_never_came_is_still_the_runs_to_tidy() -> None:
    """A stopped drill must leave the next load no save of its own: a save the server may have
    kept, whose answer was cut off when the run stopped, is counted as the run's before it goes.
    Only those keys are tidied, so no one else's note is touched."""

    async def never_answers(_: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError

    async def stop(running: Drive) -> None:
        _ = await running.save_sent.wait()
        raise NotKilled("stopped")

    drive = Drive(
        "http://library.test", ["token"], 1, Pace.NONSTOP, 30, label="a", mix={"save": 1},
        transport=httpx.MockTransport(never_answers),
    )  # fmt: skip
    with pytest.raises(NotKilled):
        asyncio.run(drive.run(stop))
    assert drive.calls == []
    assert drive.attempted == ["idea:loadtest-a-0000-00001"]
