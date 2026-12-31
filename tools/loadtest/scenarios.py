"""The runs: load at each size, number of callers and pace, then the two durability tests."""

import asyncio
import math
import resource
import secrets
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from lazar_library.workspaces import SHARED
from tools.loadtest.drive import Call, Drive, Found, Pace, call_once, started
from tools.loadtest.inside import Saved
from tools.loadtest.measure import (
    DurabilityA,
    DurabilityB,
    Hold,
    Kill,
    Load,
    Probe,
    Replaced,
    Store,
    by_kind,
    failures,
    holes,
    missing_seconds,
    usage,
)
from tools.loadtest.target import (
    DATA_DIR,
    Target,
    healthy,
    inside,
    inside_command,
    run,
    tidy,
    verify,
    wait_until_healthy,
    whole,
)

SAVE_WAIT_SECONDS = 20.0
SAVES = {"save": 1}
"""The durability tests' people only save: with the usual one save in ten calls, a kill could
fall between saves often enough to fail a run on chance."""
AFTER_RESTART_SECONDS = 10.0
DOWN_SECONDS = 30.0
"""How long after a kill the server must stop answering, or the kill is not counted."""
PROBE_SECONDS = 300.0
INDEX_SECONDS = 7200.0
"""How long a search provider may take to index every note before a run by meaning."""
SAMPLER_SECONDS = 30.0
"""How long the sampler may take to send its first sample before a load starts. A slower start
shows on the page as samples that cover too little of the load."""
SAMPLER_MARGIN_SECONDS = 5.0
HOLD_SECONDS = 30.0
"""How long the test save holds the store's write open for the kill. A kill that misses lets it
commit after this, and the kill does not count."""


class Counted(BaseModel):
    """The notes in the store, counted there, and how many of them are seeded ones."""

    notes: int
    seeded: int


class _Index(BaseModel):
    search_by_meaning: bool
    records_waiting: int | None


class _Boot(BaseModel):
    boot: str


class _Mark(BaseModel):
    mark: str | None


class _Origin(BaseModel):
    origin: str | None


def seed(target: Target, *, want: int) -> Counted:
    """Seeds notes until `want` seeded ones are in the store. Seeded keys run from 0 without a
    gap, whatever else earlier loads saved, so a reader can pick any below the count."""
    have = Counted.model_validate(inside(target, "count")[0])
    if want > have.seeded:
        for line in inside(target, "seed", str(have.seeded), str(want - have.seeded)):
            print(f"  seeded {line['seeded']} notes in {line['seconds']} s", flush=True)
    return Counted.model_validate(inside(target, "count")[0])


def disposable(target: Target, mark: str) -> None:
    """Refuses a server whose disk does not carry `mark`, which whoever set it up for a load test
    left there: everything after this writes to it, kills it or deletes from it."""
    found = _Mark.model_validate(inside(target, "disposable")[0]).mark
    if found != mark:
        raise RuntimeError("the server's disk does not carry the disposable mark given")


class _Bound(BaseModel):
    title: str


def same_origin(url: str, origin: str) -> bool:
    """Whether `url` names the host, and the port, the deployment gives as its own address: a
    domain alone, as Railway gives it, means https on its usual port."""
    asked, given = urlsplit(url), urlsplit(f"//{origin}")
    if not (asked.hostname and given.hostname):
        return False
    usual = {"https": 443, "http": 80}.get(asked.scheme)
    return asked.hostname == given.hostname and (asked.port or usual) == (given.port or 443)


def bound(target: Target) -> None:
    """Refuses an address other than the one the server's deployment gives itself, read beside the
    server, before any token is made or anything written: no token goes to another address."""
    origin = _Origin.model_validate(inside(target, "origin")[0]).origin
    if origin is None:
        raise RuntimeError(
            "the server's deployment names no address of its own (RAILWAY_PUBLIC_DOMAIN or "
            + "LOADTEST_ORIGIN)"
        )
    if not same_origin(target.url, origin):
        raise RuntimeError("the address is not the one the server's deployment gives itself")


def _still_bound(target: Target) -> bool:
    try:
        bound(target)
    except RuntimeError:
        return False
    return True


def _tidy(target: Target, owned: list[str]) -> None:
    """Deletes the notes this run saved, or tried to, and only those: `owned` holds their keys."""
    _ = tidy(target, owned)
    owned.clear()


def tokens(target: Target, how_many: int, *, run_id: str, owned: list[str]) -> list[str]:
    """Tokens for people named for this run alone; a name in use fails rather than replacing a
    token. On a server the run did not start, they are made only once `bound` showed the address
    is this server's. A note saved beside the server under a random word must then come back over
    the address, read with one of them, before anything is seeded, timed or killed: the address
    reaches this very store."""
    made = inside(target, "callers", f"loadtest-{run_id}", str(how_many))
    found = [str(line["token"]) for line in made]
    key, word = f"idea:loadtest-bind-{run_id}", secrets.token_hex(8)
    owned.append(key)
    _ = inside(target, "bind", key, word)
    wait_until_healthy(target.url)
    refused = RuntimeError("the address did not answer with the note saved beside the server")
    try:
        answered = call_once(
            target.url,
            found[0],
            tool="read",
            arguments={"collection": "note", "key": key, "workspace": SHARED},
        )
    except httpx.HTTPStatusError as error:
        raise refused from error
    if answered.failed or _Bound.model_validate(answered.body).title != word:
        raise refused
    return found


def ready(target: Target, token: str, *, mode: str) -> None:
    """The server answers, the backup has uploaded once, and `mode` searches every note."""
    wait_until_healthy(target.url)
    _ = run(*target.command(), "wait-for-backup", "600")
    began = time.monotonic()
    if mode != "local":
        _indexed(target, token, mode=mode)
    # The first local search after seeding builds the word index: minutes at 1,000,000 notes.
    answered = call_once(
        target.url, token, tool="search", arguments={"query": "warm", "mode": mode}
    )
    if answered.failed or Found.model_validate(answered.body).mode != mode:
        raise RuntimeError(f"the first search did not answer in {mode} mode")
    print(f"  the {mode} index answered after {time.monotonic() - began:.0f} s", flush=True)


def _indexed(target: Target, token: str, *, mode: str) -> None:
    """Keyword search needs the server's search index; by meaning, also its meaning provider."""
    until = time.monotonic() + INDEX_SECONDS
    while time.monotonic() < until:
        status = call_once(target.url, token, tool="index_status", arguments={})
        index = _Index.model_validate(status.body)
        if mode == "semantic" and not index.search_by_meaning:
            raise RuntimeError("the server has no provider set up for search by meaning")
        if index.records_waiting is None:
            raise RuntimeError(f"the server has no search index for {mode} search")
        if index.records_waiting == 0:
            return
        time.sleep(10)
    raise RuntimeError(f"notes were still waiting for the index after {INDEX_SECONDS:g} s")


def load(
    target: Target,
    all_tokens: Sequence[str],
    *,
    seeded: int,
    callers: int,
    pace: Pace,
    seconds: float,
    mode: str,
    owned: list[str],
) -> Load:
    # The label keeps each load's keys and request keys its own, also across runs on one server:
    # a request key used before would answer from the store without saving.
    label = f"{pace}-{callers}-{seeded}-{secrets.token_hex(3)}"
    # Every load starts on the seeded notes alone, whatever the loads before it saved.
    _tidy(target, owned)
    if mode != "local":
        _indexed(target, all_tokens[0], mode=mode)
    found = Counted.model_validate(inside(target, "count")[0])
    drive = Drive(target.url, all_tokens[:callers], seeded, pace, seconds, mode=mode, label=label)
    samples: list[dict[str, object]] = []
    before = resource.getrusage(resource.RUSAGE_SELF)

    async def both() -> int:
        """The sampler starts first, and the load once its first sample is in."""
        sampler = inside_command(target, "sample", f"{seconds + SAMPLER_MARGIN_SECONDS:g}", "1")
        sampling = await started(sampler, into=samples, within=SAMPLER_SECONDS)
        await drive.run()
        return await sampling

    exit_code = asyncio.run(both())
    owned += drive.attempted
    after = resource.getrusage(resource.RUSAGE_SELF)
    used, why = usage(samples, start=drive.began_wall, seconds=seconds, exit_code=exit_code)
    in_time = [call for call in drive.calls if call.ended <= seconds]
    measured = Load(
        notes=found.notes,
        seeded=found.seeded,
        callers=callers,
        pace=str(pace),
        mode=mode,
        seconds=seconds,
        calls_per_second=round(len(in_time) / seconds, 1),
        late=len(drive.calls) - len(in_time),
        skipped=drive.skipped,
        kinds=by_kind(drive.calls),
        failures=failures(drive.calls),
        usage=used,
        usage_missing=why,
        client_processor_seconds=round(
            after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime, 1
        ),
    )
    print(f"  {callers} callers, {pace}: {_line(measured)}", flush=True)
    return measured


def _line(measured: Load) -> str:
    parts = [f"{measured.calls_per_second} calls/s"]
    for kind, found in measured.kinds.items():
        parts.append(f"{kind} p95 {found.p95} s, {found.failed} of {found.calls} failed")
    return "; ".join(parts)


async def during_a_save(running: Drive, *, after: float) -> None:
    """Waits `after` seconds, then for a save the server has not answered yet, so that callers'
    saves are waiting when the kill is sent. The held test save in `kill_during_a_hold` is what decides
    whether the kill counts."""
    await asyncio.sleep(after)
    if running.in_flight["save"] == 0:
        running.save_sent.clear()
        _ = await asyncio.wait_for(running.save_sent.wait(), SAVE_WAIT_SECONDS)


def _saves(calls: Sequence[Call]) -> list[Saved]:
    return [call.save for call in calls if call.save is not None]


@dataclass
class Killed:
    """What the kill itself showed, on the callers' clock."""

    began: float = 0.0
    went_down: bool = False
    down: float | None = None
    """When the server was first seen down."""
    boot_before: str = ""
    hold: Hold | None = None
    """The test save held open for the kill, which the run deletes like its own saves."""


class NotKilled(RuntimeError):
    """The test save never held, or stopped first, so no kill was sent and nothing recovered."""


async def kill_during_a_hold(target: Target, running: Drive, *, killed: Killed) -> None:
    """Kills the server while a test save reports it holds, and waits until it stops answering. Callers go on meanwhile.
    Beside the server, a real test save holds the store's write open, so the callers' saves wait
    for its lock, and the kill is sent only while it says it holds and its command still runs.
    Otherwise it waits for the save to end, and raises `NotKilled`: no kill was sent, so nothing
    may be restarted or moved. `Hold.qualifies` judges afterwards whether the kill counts."""
    await during_a_save(running, after=0)
    hold = Hold(key=f"idea:loadtest-held-{secrets.token_hex(6)}", ends=running.now() + HOLD_SECONDS)
    killed.hold = hold
    holder = inside_command(target, "hold", hold.key, f"{HOLD_SECONDS:g}")
    holding = await started(holder, into=hold.said, within=SAMPLER_SECONDS)
    hold.live_at_kill = hold.live(now=running.now(), ended=holding.done())
    if not hold.live_at_kill:
        ended = await holding
        raise NotKilled(f"the test save did not hold when the kill was due (exit code {ended})")
    killed.began = running.now()
    await asyncio.to_thread(target.kill)
    until = time.monotonic() + DOWN_SECONDS
    while time.monotonic() < until:
        if not await asyncio.to_thread(healthy, target.url):
            killed.went_down, killed.down = True, running.now()
            break
        await asyncio.sleep(0.1)
    _ = await holding


def held_write(target: Target, killed: Killed) -> bool:
    """Whether the kill counts by `Hold.qualifies`, the test save looked up in the store after."""
    hold = killed.hold
    if hold is None:
        return False
    looked_up = verify(target, [Saved(key=hold.key, version=1, title="held")], data_dir=DATA_DIR)
    kept = looked_up.store_found and hold.key not in looked_up.missing
    return hold.qualifies(down=killed.down, kept=kept)


def _disk(target: Target, mark: str) -> Literal["same", "new", "other"]:
    found = _Mark.model_validate(inside(target, "disk", DATA_DIR)[0]).mark
    if found is None:
        return "new"
    return "same" if found == mark else "other"


def _kill(target: Target, drive: Drive, *, killed: Killed, mark: str) -> Kill:
    """The kill's circumstances, from when each call began and ended, and from the server after
    it. Saves open at the kill that never got their answer are looked up in the store and shown;
    the held test save alone decides whether the kill counts."""
    at = killed.began
    open_calls = [call for call in drive.calls if call.began < at < call.ended]
    open_saves = [call for call in open_calls if call.kind == "save"]
    unanswered = _saves([call for call in open_saves if call.failure is not None])
    return Kill(
        calls_open=len(open_calls),
        saves_open=len(open_saves),
        replies_lost=sum(1 for call in open_saves if call.cut),
        confirmed_before=len([call for call in drive.confirmed() if call.ended <= at]),
        confirmed_across=len([call for call in open_saves if call.failure is None]),
        open_saves_found=len(unanswered) - len(verify(target, unanswered).missing),
        went_down=killed.went_down,
        replaced=_Boot.model_validate(inside(target, "boot")[0]).boot != killed.boot_before,
        disk=_disk(target, mark),
        held_write=held_write(target, killed),
    )


def _store(target: Target, confirmed: Sequence[Call]) -> Store:
    checked = verify(target, _saves(confirmed))
    found = whole(target)
    return Store(
        found=checked.store_found and found.store_found,
        integrity=found.integrity,
        opens=found.opens,
        checked=checked.checked,
        missing=checked.missing,
    )


def _marked(target: Target) -> tuple[str, str]:
    """Leaves a new mark on the server's disk, and reads when its first process started."""
    mark = secrets.token_hex(8)
    _ = inside(target, "disk", DATA_DIR, mark)
    return mark, _Boot.model_validate(inside(target, "boot")[0]).boot


def durability_a(
    target: Target,
    all_tokens: Sequence[str],
    *,
    seeded: int,
    callers: int,
    seconds: float,
    kill_at: float,
    owned: list[str],
    lose_one: bool = False,
) -> DurabilityA:
    drive = Drive(
        target.url,
        all_tokens[:callers],
        seeded,
        Pace.NONSTOP,
        seconds,
        label=f"a-{secrets.token_hex(3)}",
        mix=SAVES,
    )
    _tidy(target, owned)
    found_notes = Counted.model_validate(inside(target, "count")[0])
    mark, boot = _marked(target)
    killed = Killed(boot_before=boot)
    healthy_at: list[float] = []

    async def kill(running: Drive) -> None:
        await asyncio.sleep(kill_at)
        # Nobody leaves while the server is down: the time is set again once it is back.
        running.seconds = math.inf
        await kill_during_a_hold(target, running, killed=killed)
        await asyncio.to_thread(target.recover_same_disk)
        await asyncio.to_thread(wait_until_healthy, target.url)
        healthy_at.append(running.now())
        running.seconds = healthy_at[0] + AFTER_RESTART_SECONDS

    try:
        asyncio.run(drive.run(kill))
    finally:
        # Tidied by the next part, even when no kill was sent and the test save committed.
        owned += [*drive.attempted, *([] if killed.hold is None else [killed.hold.key])]
    confirmed = drive.confirmed()
    if lose_one and confirmed and confirmed[0].save is not None:
        # The check of the check: a save the server confirmed is deleted, and the run must say so.
        _ = inside(target, "lose", confirmed[0].save.key)
    found = DurabilityA(
        notes=found_notes.notes,
        seeded=found_notes.seeded,
        kill=_kill(target, drive, killed=killed, mark=mark),
        confirmed=len(confirmed),
        confirmed_after_restart=sum(1 for call in confirmed if call.began >= healthy_at[0]),
        store=_store(target, confirmed),
        seconds_kill_to_healthy=round(healthy_at[0] - killed.began, 1),
        failed_after_restart=sum(
            1 for call in drive.calls if call.began >= healthy_at[0] and call.failure
        ),
    )
    print(f"  durability A: {found.model_dump_json()}", flush=True)
    return found


def _probe(target: Target, asked: Sequence[Saved], *, began: float) -> Probe:
    """Restores the backup beside the live store, as the guide's drill does, into a folder of its
    own, and asks it for the saves confirmed so far."""
    folder = f"{DATA_DIR}/loadtest-probe-{secrets.token_hex(4)}"
    try:
        _ = run(*target.command(), "mkdir", folder, seconds=PROBE_SECONDS)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return Probe(began=began, asked=len(asked), held=[], failed="no folder of its own")
    try:
        _ = run(
            *target.command(),
            *("lazar-library", "backup", "restore", "--target", f"{folder}/library.sqlite3"),
            seconds=PROBE_SECONDS,
        )
        checked = verify(target, asked, data_dir=folder)
    except subprocess.CalledProcessError as error:
        return Probe(began=began, asked=len(asked), held=[], failed=f"exit code {error.returncode}")
    except subprocess.TimeoutExpired:
        return Probe(began=began, asked=len(asked), held=[], failed="it timed out")
    finally:
        _ = run(*target.command(), "rm", "-rf", folder, check=False)
    if not checked.store_found or checked.checked != len(asked):
        failed = f"it made no store, or checked {checked.checked} of {len(asked)} saves"
        return Probe(began=began, asked=len(asked), held=[], failed=failed)
    missing = set(checked.missing)
    held = [save.key for save in asked if save.key not in missing]
    return Probe(began=began, asked=len(asked), held=held, failed=None)


@dataclass
class Moved:
    replaced: Replaced
    kill: Kill | None
    store: Store | None
    seconds: float
    """From the move until the restore was done or refused."""


def after_the_move(
    target: Target, *, drive: Drive, killed: Killed, mark: str, disposable: str | None
) -> Moved:
    """B's new disk: the backup is restored onto it only once the old server is known held off
    and the deployment reached is still the run's, and its kill and store are looked at only when
    the disk was seen made cleanly. A refused disk may be another's or the old one, so nothing
    after the refusal opens its store."""
    began = time.monotonic()
    target.new_disk()
    held_off = target.held_off()
    same_address = disposable is None or _still_bound(target)
    recovered: dict[str, object] = {
        "fresh": False, "owned": False, "standby": False, "restored": False
    }  # fmt: skip
    # While the old server may still upload, a restore could hold saves sent after the kill.
    if same_address and held_off is True:
        recovered = inside(target, "recover", DATA_DIR, disposable or "")[0]
    replaced = Replaced.model_validate(
        {**recovered, "same_address": same_address, "held_off": held_off}
    )
    seconds = round(time.monotonic() - began, 1)
    if not replaced.seen:
        return Moved(replaced, None, None, seconds)
    kill = _kill(target, drive, killed=killed, mark=mark)
    return Moved(replaced, kill, _store(target, drive.confirmed()), seconds)


def durability_b(
    target: Target,
    all_tokens: Sequence[str],
    *,
    seeded: int,
    callers: int,
    seconds: float,
    kill_at: float,
    disposable: str | None,
) -> DurabilityB:
    """`disposable` is the mark the new disk must carry, where the run did not make it itself."""
    _ = run(*target.command(), "wait-for-backup", "600")
    drive = Drive(
        target.url,
        all_tokens[:callers],
        seeded,
        Pace.NONSTOP,
        seconds,
        label=f"b-{secrets.token_hex(3)}",
        mix=SAVES,
    )
    mark, boot = _marked(target)
    killed = Killed(boot_before=boot)
    probes: list[Probe] = []

    async def probe_then_kill(running: Drive) -> None:
        await asyncio.sleep(kill_at / 2)
        # The callers go on through the probe, however long it takes, so the kill finds saves.
        running.seconds = math.inf
        began = running.now()
        asked = _saves(running.confirmed())
        probes.append(await asyncio.to_thread(_probe, target, asked, began=began))
        await asyncio.sleep(max(0.0, kill_at - running.now()))
        await kill_during_a_hold(target, running, killed=killed)
        running.seconds = running.now()

    asyncio.run(drive.run(probe_then_kill))
    moved = after_the_move(target, drive=drive, killed=killed, mark=mark, disposable=disposable)
    confirmed = drive.confirmed()
    probe = probes[0]
    missing: set[str] = set() if moved.store is None else set(moved.store.missing)
    found = DurabilityB(
        kill=moved.kill,
        replaced=moved.replaced,
        killed_at=round(killed.began, 3),
        probe=probe,
        confirmed=len(confirmed),
        store=moved.store,
        missing_probe_held=sorted(missing & set(probe.held)),
        missing_seconds_before_kill=missing_seconds(confirmed, missing, killed_at=killed.began),
        missing_across=sum(
            1
            for call in confirmed
            if call.save and call.save.key in missing and call.ended > killed.began
        ),
        holes=holes(confirmed, missing),
        restore_seconds=moved.seconds,
    )
    print(f"  durability B: {found.model_dump_json()}", flush=True)
    return found
