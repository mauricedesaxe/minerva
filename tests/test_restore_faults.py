"""The backup plan: an unfinished restore never loses the old store, and no order of failures lets a
restored store continue the old one's replica path.

The rules, checked on the real code for every place a restore into the live store can break off:

1. The old store's rows are still there, in place or moved aside.
2. A replica path only ever receives one store's history.
3. Whatever broke, the next plain start works and replicates what then stands at the store's place.
4. If the storage fails, the restore either succeeds, or the old store is still in place and its
   backup runs. Version 0.3.0 broke this.

A process that dies is played by an exception raised at each line of the replication modules that a
run reaches. A service that fails is played by each call to storage or launchd failing, before it
took effect and after. Storage also fails for good, from each of its calls on. Each different state
left behind is then followed by a restart of the
computer, a write, a start and another restore, and a start or a write may itself die at each line.
"""

import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from itertools import product
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING

import pytest
from returns.result import Failure, Result

from lazar_library import backup, replica, replica_health
from lazar_library.object_storage import (
    Bucket,
    ObjectBucket,
    StorageAccess,
    StorageError,
    Unavailable,
)
from lazar_library.replica_domain import Ran, configured
from tests.backup_world import (
    SOURCES,
    Terminal,
    World,
    channels,
    restore_from,
    seed_channels,
    store_bytes,
)

if TYPE_CHECKING:
    from _typeshed import TraceFunction

WATCHED = frozenset(str(module.__file__) for module in (backup, replica, replica_health))
OLD, RESTORED = ["C9"], ["C1"]


class Died(BaseException):
    """Not an Exception, so no handler in the code under test can catch it."""


def dies_at(step: int, action: Callable[[], object]) -> bool:
    """Run an action and end it just before its nth watched line. False if it finished first."""
    reached = 0

    def watch(frame: FrameType, event: str, _argument: object) -> "TraceFunction | None":
        nonlocal reached
        if frame.f_code.co_filename not in WATCHED:
            return None
        if event == "line":
            reached += 1
            if reached == step:
                raise Died
        return watch

    before = sys.gettrace()
    sys.settrace(watch)
    try:
        _ = action()
    except Died:
        return True
    finally:
        sys.settrace(before)
    return False


@dataclass
class Fault:
    """Fails one call to storage or launchd, counted from 1. A lost reply took effect first. In an
    outage, storage fails from that call on, and launchd works."""

    call: int = 0
    lost_reply: bool = False
    outage: bool = False
    made: int = 0
    storage_failed: bool = False

    def strikes(self, *, storage: bool) -> bool:
        self.made += 1
        struck = storage and self.made >= self.call if self.outage else self.made == self.call
        self.storage_failed |= struck and storage
        return struck

    def takes_effect(self) -> bool:
        """Only the first call of an outage can have reached the storage."""
        return self.lost_reply and self.made == self.call


type Files = tuple[tuple[str, bytes | None], ...]


@dataclass(frozen=True)
class State:
    """Everything that outlives a process."""

    files: Files
    objects: tuple[tuple[str, bytes], ...]
    agent: str | None
    received: tuple[tuple[str, tuple[str, ...]], ...]


class Computer(World):
    """A world that records which store's rows each replica path received."""

    def __init__(self, folder: Path, runtime_root: Path, *, mac: bool) -> None:
        super().__init__(folder, runtime_root)
        self.fault: Fault = Fault()
        self.config: Path = self.deps.runtime.config
        """Read once: a call into the watched modules from here would count as one of their steps."""
        self.agent_config: str | None = None
        """What the running agent read when it started. Changing the file does not reach it."""
        self.received: set[tuple[str, tuple[str, ...]]] = set()
        self.roots: tuple[Path, ...] = (
            self.deps.settings.data_dir,
            self.deps.runtime.root,
            self.deps.runtime.agents,
        )
        launch = self.deps.launchctl
        connect = self.deps.bucket
        self.deps = replace(
            self.deps,
            launchd=mac,
            launchctl=lambda argv: self._launchctl(argv, launch),
            bucket=lambda access, name: self._bucket(connect, access, name=name),
            become=lambda _argv: self.upload(self.config.read_text()),
        )
        self.run: Terminal = Terminal(self)

    def upload(self, config: str) -> None:
        """What a running Litestream does: send the store its config names to the path beside it."""
        named = configured(config)
        if named is not None and Path(named[1]).is_file():
            self.received.add((named[0], tuple(channels(Path(named[1])))))

    def agent_uploads(self) -> None:
        if self.launchd.loaded:
            assert self.agent_config is not None
            self.upload(self.agent_config)

    def _agent_starts(self) -> None:
        self.agent_config = self.config.read_text() if self.config.is_file() else ""
        self.launchd.loaded = True
        self.agent_uploads()

    def _launchctl(self, argv: Sequence[str], launch: Callable[[Sequence[str]], Ran]) -> Ran:
        self.agent_uploads()
        strikes = argv[0] != "print" and self.fault.strikes(storage=False)
        if strikes and not self.fault.takes_effect():
            return Ran(5, "refused")
        ran = launch(argv)
        if argv[0] == "bootstrap":
            self._agent_starts()
        return Ran(5, "no reply") if strikes else ran

    def _bucket(
        self,
        connect: Callable[[StorageAccess, Bucket], ObjectBucket],
        access: StorageAccess,
        *,
        name: Bucket,
    ) -> ObjectBucket:
        real = connect(access, name)

        def faulty[**P, T](
            call: Callable[P, Result[T, StorageError]],
        ) -> Callable[P, Result[T, StorageError]]:
            def attempt(*args: P.args, **kwargs: P.kwargs) -> Result[T, StorageError]:
                if not self.fault.strikes(storage=True):
                    return call(*args, **kwargs)
                if self.fault.takes_effect():
                    _ = call(*args, **kwargs)
                return Failure(Unavailable("Call", "no reply"))

            return attempt

        return ObjectBucket(faulty(real.put_file), faulty(real.get_file), faulty(real.delete))

    def save(self) -> State:
        files: list[tuple[str, bytes | None]] = []
        for root in self.roots:
            for path in sorted(root.rglob("*")):
                files.append((str(path), path.read_bytes() if path.is_file() else None))
        objects = tuple(sorted(self.bucket.objects.items()))
        agent = self.agent_config if self.launchd.loaded else None
        return State(tuple(files), objects, agent, tuple(sorted(self.received)))

    def load(self, state: State) -> None:
        for root in self.roots:
            shutil.rmtree(root, ignore_errors=True)
            root.mkdir(mode=0o700)
        for name, content in state.files:
            if content is None:
                Path(name).mkdir(parents=True, exist_ok=True)
            else:
                Path(name).parent.mkdir(parents=True, exist_ok=True)
                _ = Path(name).write_bytes(content)
        self.bucket.objects = dict(state.objects)
        self.launchd.loaded = state.agent is not None
        self.agent_config = state.agent
        self.received = set(state.received)
        self.fault = Fault()

    def restart(self) -> None:
        """Turn the computer off and on. launchd loads each plist it finds, and a service manager
        starts the foreground command."""
        self.launchd.loaded = False
        if not self.deps.launchd:
            self.start()
        elif self.deps.runtime.plist.is_file():
            self._agent_starts()

    def start(self) -> int:
        if self.deps.launchd:
            return self.run("install")
        return backup.run(replace(self.run.deps, log=self.logged.append))

    def write(self) -> None:
        replica_health.check_after_write(self.deps.settings.data_dir, self.deps)

    def check(self, story: object) -> None:
        self.agent_uploads()
        held = [channels(path) for path in self.copies()]
        assert OLD in held, f"the old store is lost after {story}: {held}"
        paths = [path for path, _rows in self.received]
        assert len(paths) == len(set(paths)), f"one path took two stores after {story}"

    def check_left_in_place(self, code: int, story: str) -> None:
        """What a restore with this exit code may leave when only the storage failed."""
        story = f"{story}: {self.run.text}"
        assert channels(self.deps.store) == (OLD if code else RESTORED), story
        assert self.launchd.loaded == self.deps.launchd, story
        assert not self.deps.runtime.hold.exists(), story
        self.check(story)
        self.check_a_plain_start_replicates(story)

    def copies(self) -> list[Path]:
        store = self.deps.store
        found = [store, *store.parent.glob(f"{store.name}.before-restore-*")]
        return [
            path for path in found if path.is_file() and not path.name.endswith(("-wal", "-shm"))
        ]

    def check_a_plain_start_replicates(self, story: object) -> None:
        self.logged.clear()
        started = self.start()
        if self.deps.launchd:
            assert started == 0, f"{story}: {self.run.text}"
        self.check(story)
        named = configured(self.config.read_text())
        assert named is not None, story
        assert self.pointer() == list(named), story
        assert not self.deps.runtime.hold.exists(), story


@pytest.fixture(params=["macOS", "Linux"])
def computer(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Computer]:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ll-") as root:
        built = Computer(tmp_path, Path(root), mac=request.param == "macOS")
        built.replica_copy = store_bytes(tmp_path, "replica", *RESTORED)
        seed_channels(built.deps.store.parent, *OLD)
        _ = built.start()
        built.clock += timedelta(hours=1)
        yield built


def _states_a_broken_restore_leaves(computer: Computer) -> dict[State, str]:
    """Every different state, with one way to reach it."""
    healthy = computer.save()
    left: dict[State, str] = {}

    def restore() -> int:
        return computer.run("restore", replace=True)

    step = 1
    while dies_at(step, restore):
        _ = left.setdefault(computer.save(), f"a restore that died at step {step}")
        computer.load(healthy)
        step += 1
    assert channels(computer.deps.store) == RESTORED
    _ = left.setdefault(computer.save(), "a whole restore")
    calls = computer.fault.made
    for lost_reply, outage, call in product((False, True), (False, True), range(1, calls + 1)):
        computer.load(healthy)
        computer.fault = Fault(call, lost_reply, outage)
        _ = restore()
        assert computer.fault.made >= call
        computer.fault = Fault()
        story = f"a restore whose call {call} failed, {lost_reply=}, {outage=}"
        _ = left.setdefault(computer.save(), story)
    return left


@pytest.mark.parametrize("source", SOURCES)
def test_storage_that_fails_leaves_the_old_store_in_place_and_its_backup_running(
    computer: Computer, tmp_path: Path, *, source: str
) -> None:
    given = restore_from(source, computer, folder=tmp_path)
    healthy = computer.save()
    assert computer.run("restore", replace=True, **given) == 0, computer.run.text
    calls = computer.fault.made
    refused = 0
    for lost_reply, outage, call in product((False, True), (False, True), range(1, calls + 1)):
        computer.load(healthy)
        computer.fault = Fault(call, lost_reply, outage)
        code = computer.run("restore", replace=True, **given)
        if computer.fault.storage_failed:
            computer.fault = Fault()
            computer.check_left_in_place(code, f"{call=} {lost_reply=} {outage=}")
            refused += code
    # A restore from a local file needs storage only where it restarts the backup itself.
    assert (refused > 0) == (computer.deps.launchd or source != "file")


def test_whatever_breaks_a_restore_the_old_store_survives_and_its_path_takes_no_other(
    computer: Computer,
) -> None:
    for state, broke in _states_a_broken_restore_leaves(computer).items():
        for restarted in (False, True):
            computer.load(state)
            if restarted:
                computer.restart()
            computer.check(broke)
            computer.write()
            computer.check((broke, "a write"))
            computer.check_a_plain_start_replicates((broke, f"{restarted=}"))


def test_a_start_or_a_write_that_dies_after_a_broken_restore_is_as_safe(
    computer: Computer,
) -> None:
    for state, broke in _states_a_broken_restore_leaves(computer).items():
        for name, action in (("start", computer.start), ("write", computer.write)):
            step = 1
            computer.load(state)
            while dies_at(step, action):
                story = (broke, f"a {name} that died at step {step}")
                computer.check(story)
                computer.restart()
                computer.check(story)
                computer.check_a_plain_start_replicates(story)
                computer.load(state)
                step += 1


def test_a_second_restore_after_a_broken_one_brings_the_store_back(computer: Computer) -> None:
    for state, broke in _states_a_broken_restore_leaves(computer).items():
        computer.load(state)
        computer.clock += timedelta(minutes=1)
        path = "replica/teahouse-20261021T080000Z"
        assert computer.run("restore", path=path, replace=True) == 0, (
            f"{broke}: {computer.run.text}"
        )
        assert channels(computer.deps.store) == RESTORED
        computer.check_a_plain_start_replicates(broke)
