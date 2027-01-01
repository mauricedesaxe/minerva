"""What one run measured, kept as JSON so the results page is written from it and nothing else."""

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import pairwise
from typing import ClassVar, Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator

from tools.loadtest.drive import Call

COVERED = 0.9
"""Share of a load's time the samples must span before the server's use is shown at all."""


class Times(BaseModel):
    """Times of the calls that succeeded, in seconds."""

    calls: int
    failed: int
    typical: float | None
    p95: float | None
    slowest: float | None


class Usage(BaseModel):
    """The server's container, from its own counters, between the first and last sample. A counter
    it could not read is None, and shown as not measured."""

    samples: int
    seconds_covered: float
    processors_used_mean: float | None
    processors_used_peak: float | None
    memory_peak_bytes: int | None
    """The highest memory in use at a sample of this load, not since the container started."""
    disk_read_bytes: int | None
    disk_written_bytes: int | None
    net_received_bytes: int | None
    net_sent_bytes: int | None
    store_bytes: int | None


class Load(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    notes: int
    """Notes in the store when the load began, counted there."""
    seeded: int
    """Of those, the invented ones the run seeded; the rest were saved by earlier loads."""
    callers: int
    pace: str
    mode: str
    seconds: float
    calls_per_second: float
    """Calls that ended within the load's time, per second of it."""
    late: int
    """Calls sent within the time that ended after it. Their times are in `kinds`."""
    skipped: int
    """Normal-pace turns missed because a person's last call had not ended."""
    kinds: dict[str, Times]
    failures: dict[str, int]
    usage: Usage | None
    usage_missing: str | None
    """Why `usage` is None."""
    client_processor_seconds: float
    """The callers' own processor time. Near the run's length times the client's processors, the
    client and not the server may have set the pace."""


def percentile(values: Sequence[float], share: float) -> float | None:
    """The nearest-rank percentile: the smallest value that at least `share` of them reach."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def times(calls: Sequence[Call]) -> Times:
    good = [call.seconds for call in calls if call.failure is None]
    return Times(
        calls=len(calls),
        failed=len(calls) - len(good),
        typical=percentile(good, 0.5),
        p95=percentile(good, 0.95),
        slowest=max(good) if good else None,
    )


def by_kind(calls: Sequence[Call]) -> dict[str, Times]:
    kinds = sorted({call.kind for call in calls})
    return {kind: times([call for call in calls if call.kind == kind]) for kind in kinds}


def failures(calls: Sequence[Call]) -> dict[str, int]:
    return dict(Counter(call.failure for call in calls if call.failure is not None))


def _number(sample: Mapping[str, object], name: str) -> float | None:
    value = sample.get(name)
    return float(value) if isinstance(value, int | float) else None


def usage(
    samples: Sequence[Mapping[str, object]], *, start: float, seconds: float, exit_code: int
) -> tuple[Usage | None, str | None]:
    """The server's use over a load, or why it is not shown. Only samples the callers received
    within the load's own window count: the server's clock may differ from theirs, and the
    sampler starts and ends at other times than the load."""
    if exit_code != 0:
        return None, f"the sampler stopped with exit code {exit_code}"
    samples = [
        sample
        for sample in samples
        if (received := _number(sample, "received")) is not None
        and start <= received <= start + seconds
    ]
    covered = _covered(samples)
    if covered < COVERED * seconds:
        return None, f"the samples covered {covered:.0f} s of the load's {seconds:g} s"
    first, last = samples[0], samples[-1]

    def grew(name: str) -> int | None:
        before, after = _number(first, name), _number(last, name)
        return None if before is None or after is None else int(after - before)

    used = _processors(samples)
    memory = [_number(sample, "memory_current") for sample in samples]
    known = [value for value in memory if value is not None]
    store = _number(last, "store_bytes")
    return (
        Usage(
            samples=len(samples),
            seconds_covered=round(covered, 1),
            processors_used_mean=round(sum(used) / len(used), 2) if used else None,
            processors_used_peak=round(max(used), 2) if used else None,
            memory_peak_bytes=int(max(known)) if known and len(known) == len(memory) else None,
            disk_read_bytes=grew("disk_read_bytes"),
            disk_written_bytes=grew("disk_written_bytes"),
            net_received_bytes=grew("net_received_bytes"),
            net_sent_bytes=grew("net_sent_bytes"),
            store_bytes=None if store is None else int(store),
        ),
        None,
    )


def _covered(samples: Sequence[Mapping[str, object]]) -> float:
    """Seconds from the first sample received to the last."""
    stamps = [
        stamp for stamp in (_number(sample, "received") for sample in samples) if stamp is not None
    ]
    return max(stamps) - min(stamps) if len(stamps) >= 2 else 0.0


def _processors(samples: Sequence[Mapping[str, object]]) -> list[float]:
    """Processors in use between each two samples, or none when a sample lacks a counter."""
    read = [(_number(sample, "at"), _number(sample, "cpu_usec")) for sample in samples]
    known = [(at, spent) for at, spent in read if at is not None and spent is not None]
    if len(known) < len(read):
        return []
    return [
        (spent_after - spent_before) / 1e6 / max(1e-9, after - before)
        for (before, spent_before), (after, spent_after) in pairwise(known)
    ]


class Kill(BaseModel):
    """What was going on when the server was killed, on the callers' clock, and what showed it
    really died. The kill began when it was asked for and ended when its command returned."""

    calls_open: int
    """Calls sent before the kill began and not answered before it."""
    saves_open: int
    replies_lost: int
    """Open saves whose connection broke with no answer. A refused connection or an error the
    server sent back is not counted."""
    confirmed_before: int
    """Saves answered as done before the kill began."""
    confirmed_across: int
    """Saves sent before the kill and answered after it began: they are checked, and counted
    apart from the saves confirmed before it."""
    open_saves_found: int
    """Open saves with no answer that the store holds anyway. Shown, but no evidence of the kill."""
    went_down: bool
    """The server stopped answering its health check after the kill."""
    replaced: bool
    """The container's first process afterwards is a new one."""
    disk: Literal["same", "new", "other"]
    """The disk the server came back on, by the mark the run left on the old one."""
    held_write: bool
    """The kill counts, as `Hold.qualifies` decides from the test save's evidence: a holding marker
    before the kill was sent, the server seen down within the hold window, no commit marker, and
    the save not found in the store checked afterwards. What stopped the save is not known."""

    def problems(self, *, disk: Literal["same", "new"]) -> list[str]:
        """Why the kill does not count, if it does not."""
        found: list[str] = []
        if not (self.went_down and self.replaced):
            found.append(
                "the server was not seen to die and come back as a new process "
                + f"(went down {self.went_down}, replaced {self.replaced})"
            )
        if self.confirmed_before < 1:
            found.append("no save was confirmed before the kill")
        if not self.held_write:
            found.append(
                "the held test save's evidence is missing: it needs a holding marker before the "
                + "kill was sent, the server seen down within the hold window, no commit marker, "
                + "and the save not found in the store checked afterwards"
            )
        if self.disk != disk:
            found.append(f"it came back on the {self.disk} disk, not the {disk} one")
        return found


class Hold(BaseModel):
    """The real test save that holds the store's write open while the kill is sent."""

    key: str
    ends: float
    """On the callers' clock, the soonest its hold could end and commit: when it was started, plus
    the time it holds. A server seen down before then was down within the hold window."""
    said: list[dict[str, object]] = []
    live_at_kill: bool = False
    """It had said it held this key, and its command was still running, when the kill was sent.
    Without that no kill is sent."""

    @property
    def holding(self) -> bool:
        return any(line.get("holding") == self.key for line in self.said)

    @property
    def committed(self) -> bool:
        return any(line.get("committed") == self.key for line in self.said)

    def live(self, *, now: float, ended: bool) -> bool:
        """Whether a kill may be sent `now`: it said it holds, not that it committed, its command has not ended, and its hold cannot have ended yet. A holding line
        that arrives late, buffered on the way, is no sign it still holds."""
        return self.holding and not self.committed and not ended and now < self.ends

    def qualifies(self, *, down: float | None, kept: bool) -> bool:
        """Whether the kill counts: a holding marker before the kill was sent, the server seen
        down before its hold could end, no commit marker, and its save not found in the store
        checked afterwards, which in B is the restored copy, not the old disk. These are
        observations: they do not show what ended the save. How its command ended is no evidence: the hold runs in a session of
        its own and ignores hangups and terminations, so the end of the command's session does
        not end it. A SIGKILL of the hold alone, in the moment between the kill being sent and
        the server dying, would look the same: that is not ruled out."""
        return (
            self.live_at_kill
            and self.holding
            and not self.committed
            and down is not None
            and down < self.ends
            and not kept
        )


class Replaced(BaseModel):
    """How B's new disk was seen to be made, beside the new server, before it served anything."""

    same_address: bool
    """After the move, the server reached to run programs on still gives itself the run's address."""
    held_off: bool | None
    """The old server was not seen to start again on its old disk between the kill and the move,
    so it sent the backup nothing after the kill. None when the host cannot tell."""
    fresh: bool
    """The disk held no store and no mark but the disposable one: it is not the old one."""
    owned: bool
    """It carried the disposable mark the run was given, where the run did not make it itself."""
    standby: bool
    """Nobody had a token there, and nothing served or backed up, before the restore. Looked at only
    on a disk that is new and marked."""
    restored: bool
    """The restore onto it succeeded, and left a store. It runs only when all the above held."""

    @property
    def seen(self) -> bool:
        return (
            self.same_address
            and self.held_off is True
            and self.fresh
            and self.owned
            and self.standby
            and self.restored
        )


class Store(BaseModel):
    """The store after the kill, as SQLite and the library read it."""

    found: bool
    integrity: str
    opens: bool
    checked: int
    """Confirmed saves looked up in it."""
    missing: list[str]

    @property
    def whole(self) -> bool:
        return self.found and self.integrity == "ok" and self.opens


class DurabilityA(BaseModel):
    """Started again on the same disk after a kill sent while a test save reported it held the write."""

    notes: int
    """Notes in the store when it began, counted there, after the loads' saves were deleted."""
    seeded: int
    kill: Kill
    confirmed: int
    """Every save answered as done: before, across and after the kill."""
    confirmed_after_restart: int
    store: Store
    seconds_kill_to_healthy: float
    failed_after_restart: int


class Probe(BaseModel):
    """A restore from the backup during the run, beside the live store. The saves it holds are
    known to be in the backup, so a later restore must hold them too."""

    began: float
    """When it started, on the callers' clock. It was asked about saves confirmed before then."""
    asked: int
    held: list[str]
    """Keys of the saves it held."""
    failed: str | None


class DurabilityB(BaseModel):
    """After a kill sent while a test save reported it held the write, the disk lost, and the backup
    restored onto a new one."""

    kill: Kill | None
    """None when the new disk was refused: nothing there is opened or looked at after that."""
    replaced: Replaced
    killed_at: float
    """On the callers' clock."""
    probe: Probe
    confirmed: int
    store: Store | None
    """None when the new disk was refused, as for `kill`."""
    missing_probe_held: list[str]
    """Saves the probe found in the backup, and the restore after the kill lacks. Must be none."""
    missing_seconds_before_kill: float | None
    """From the earliest missing save answered before the kill to the kill. None when none is."""
    missing_across: int
    """Missing saves answered after the kill began, apart from that interval."""
    holes: int
    """Missing saves answered before a save the restore kept: a loss that is not just the end."""
    restore_seconds: float

    @model_validator(mode="after")
    def _looked_at_only_when_seen(self) -> Self:
        if {self.kill is None, self.store is None} != {not self.replaced.seen}:
            raise ValueError("the kill and store are looked at exactly when the new disk was seen")
        return self

    @property
    def established(self) -> bool:
        """The backup was shown to hold confirmed saves, so a loss of them would show."""
        return self.probe.failed is None and bool(self.probe.held)


def holes(confirmed: Sequence[Call], missing: set[str]) -> int:
    kept = [call.ended for call in confirmed if call.save and call.save.key not in missing]
    newest_kept = max(kept, default=-math.inf)
    return sum(
        1
        for call in confirmed
        if call.save and call.save.key in missing and call.ended < newest_kept
    )


def missing_seconds(
    confirmed: Sequence[Call], missing: set[str], *, killed_at: float
) -> float | None:
    lost = [
        call.ended
        for call in confirmed
        if call.save and call.save.key in missing and call.ended <= killed_at
    ]
    return round(killed_at - min(lost), 3) if lost else None


class Facts(BaseModel):
    version: str
    driver_commit: str
    """The commit of this repository that drove the run. The server ran `image`."""
    date: str
    command: str
    platform: str
    """`docker` for a run that started its own server, else what the server's surroundings showed,
    such as `railway`, or `remote` when they showed nothing known."""
    image: str
    image_id: str | None
    server: dict[str, object]
    """What the server's container reported: limits it measured, processor model and version."""
    processors_given: float | None
    memory_given: str | None
    client: dict[str, object]
    same_computer: bool | None
    """Whether the callers ran on the server's computer. None when the run could not tell."""
    cost_usd: float | None
    """What the run cost, as its host billed it. None when nobody gave it."""


class Results(BaseModel):
    facts: Facts
    strict: bool
    """Whether a failed call stops publishing, as in the short check on every pull request."""
    durability_asked: bool
    complete: bool = False
    """Set only once every part asked for ran to its end."""
    loads: list[Load] = []
    durability_a: DurabilityA | None = None
    durability_b: DurabilityB | None = None
    unmeasured: list[str] = []
    """Durability tests that stopped before their kill, each with why."""
