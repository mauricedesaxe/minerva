"""The backup plan: a replica path holds the history of one store. A second store, or the same one
restored to an earlier moment, always gets a path of its own."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from itertools import product
from pathlib import Path

import pytest

from lazar_library import replica
from lazar_library.replica_domain import (
    Pointer,
    ReplicaPath,
    render_config,
)
from lazar_library.store import DB_FILE
from tests.backup_world import (
    ACCESS,
    BINARY_BYTES,
    FIRST_PATH,
    NOW,
    POINTER,
    PREFIX,
    SAVED,
    Terminal,
    World,
    channels,
    make_world,
    seed_channels,
    store_bytes,
)

SAVED_STORE = "/Users/reader/teahouse data/teahouse.sqlite3"


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    yield from make_world(tmp_path)


OTHER_PATH = f"{PREFIX}20261001T000000Z"
type Named = tuple[str, str] | None
"""A replica path, and whose store is said to have written it."""
NAMED: tuple[Named, ...] = (
    None,
    *product((FIRST_PATH, OTHER_PATH), ("this store", "another store")),
)


def _record(world: World, *, pointed: Named, recorded: Named, kept_in: str) -> None:
    """Leave the pointer and this computer's record as a backup or an uninstall left them."""
    runtime = world.deps.runtime
    stores = {"this store": world.deps.store, "another store": Path("/elsewhere") / DB_FILE}
    world.bucket.objects.clear()
    runtime.config.unlink(missing_ok=True)
    runtime.last_path.unlink(missing_ok=True)
    if pointed is not None:
        kept = Pointer(ReplicaPath(pointed[0]), str(stores[pointed[1]]))
        world.bucket.objects[POINTER] = kept.render().encode()
    if recorded is None:
        return
    path, store = ReplicaPath(recorded[0]), stores[recorded[1]]
    if kept_in == "config":
        settings = replace(world.deps.settings, data_dir=store.parent)
        _ = runtime.config.write_text(render_config(settings, ACCESS, path=path))
    else:
        _ = runtime.last_path.write_text(Pointer(path, str(store)).render())


@pytest.mark.parametrize("kept_in", ["config", "last path"])
def test_a_path_is_continued_only_by_the_store_and_computer_that_wrote_it(
    world: World, kept_in: str
) -> None:
    """Rule: replication continues a path only when the pointer in the bucket and this computer's
    own record both name that path and this store. Every other pair starts a path never used."""
    world.deps.runtime.root.mkdir()
    world.clock = NOW + timedelta(hours=1)
    state = replica.local_state(world.deps.store)
    unused = f"{PREFIX}20261021T090000Z"
    continued = {(path, "this store"): path for path in (FIRST_PATH, OTHER_PATH)}
    for pointed, recorded in product(NAMED, NAMED):
        case = (pointed, recorded)
        _record(world, pointed=pointed, recorded=recorded, kept_in=kept_in)
        state.mkdir(exist_ok=True)

        started = replica.install(world.deps).unwrap()

        agreed = continued.get(pointed) if pointed is not None and pointed == recorded else None
        assert started == (agreed or unused), case
        assert world.pointer() == [started, str(world.deps.store)], case
        assert state.exists() == (agreed is not None), f"{case}: Litestream's old files"


@pytest.mark.parametrize("moved", [timedelta(0), -timedelta(days=400), timedelta(seconds=1)])
def test_a_new_path_is_later_than_the_current_one_whatever_the_clock_says(
    world: World, moved: timedelta
) -> None:
    first = replica.install(world.deps).unwrap()
    world.clock = NOW + moved
    replica.forget(world.deps)

    second = replica.install(world.deps).unwrap()

    assert second > first


def test_a_job_the_earlier_program_set_up_keeps_its_path_until_a_restore(world: World) -> None:
    """A folder that holds only what the earlier program wrote is enough to continue its path."""
    runtime = world.deps.runtime
    runtime.root.mkdir()
    runtime.binary.write_bytes(BINARY_BYTES)
    runtime.agents.mkdir()
    runtime.plist.write_bytes((SAVED / "agent.plist").read_bytes())
    for saved, place in (("litestream.yml", runtime.config), ("CURRENT", runtime.root / "seen")):
        text = (SAVED / saved).read_text()
        assert SAVED_STORE in text
        place.write_text(text.replace(SAVED_STORE, str(world.deps.store)))
    pointer = (runtime.root / "seen").read_bytes()
    (runtime.root / "seen").unlink()
    world.bucket.objects[POINTER] = pointer
    world.launchd.loaded = True
    state = replica.local_state(world.deps.store)
    state.mkdir()
    terminal = Terminal(world)

    for start in ("first install", "install again", "install after a restart of the computer"):
        world.clock += timedelta(hours=1)
        world.launchd.loaded = start != "install after a restart of the computer"

        assert terminal("install") == 0, f"{start}: {terminal.text}"

        assert world.bucket.objects == {POINTER: pointer}, start
        assert replica.replicated(world.deps) == Pointer(
            ReplicaPath(FIRST_PATH), str(world.deps.store)
        ), start
        assert state.exists(), f"{start}: Litestream continues from its own files"
    assert world.downloads == 0


class _PowerCut(BaseException):
    pass


def test_after_a_restore_that_broke_off_the_next_install_leaves_the_old_history_readable(
    world: World, tmp_path: Path
) -> None:
    """Once the record of the old path is deleted, only a restore that names it uses it again."""
    seed_channels(world.deps.settings.data_dir, "saved")
    terminal = Terminal(world)
    assert terminal("install") == 0
    world.replica_copy = store_bytes(tmp_path, "copy", "saved")

    def cut(operation: str) -> None:
        if operation == "get" and replica.replicated(world.deps) is None:
            raise _PowerCut

    world.bucket.before = cut
    with pytest.raises(_PowerCut):
        _ = terminal("restore", replace=True)
    world.bucket.before = lambda _operation: None
    assert world.pointer()[0] == FIRST_PATH
    world.clock += timedelta(hours=1)

    assert terminal("install") == 0
    assert world.pointer() == [f"{PREFIX}20261021T090000Z", str(world.deps.store)]

    target = tmp_path / "old.sqlite3"
    assert terminal("restore", path=FIRST_PATH, target=target) == 0, terminal.text
    assert f'path: "{FIRST_PATH}"' in world.restore_configs[-1]
    assert channels(target) == ["saved"]
