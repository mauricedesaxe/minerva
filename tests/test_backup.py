"""The backup plan: status, install, uninstall and restore, where a restore proves its copy first and
moves the old store aside, never over it."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from functools import partial
from pathlib import Path

import pytest
from pydantic import ValidationError

from lazar_library import replica
from lazar_library.backup_input import BackupInput
from lazar_library.object_storage import AuthRejected, StorageError, Unavailable
from lazar_library.replica_domain import Ran, Runtime
from lazar_library.replica_health import check_after_write
from lazar_library.store import DB_FILE
from tests.backup_world import (
    BUCKET,
    FIRST_PATH,
    NOW,
    POINTER,
    PREFIX,
    SOURCES,
    UNREADABLE,
    Terminal,
    World,
    channels,
    dumped_rows,
    gzipped,
    make_world,
    restore_from,
    seed_channels,
    store_bytes,
)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    yield from make_world(tmp_path)


def test_install_names_the_path_and_uninstall_stops_the_agent(world: World) -> None:
    run = Terminal(world)

    assert run("status") == 1
    assert run.said.output == "The replication agent is not loaded. Run `backup install`.\n"
    assert run("install") == 0, run.text
    assert run.said.output == f"Replicating {world.deps.store} to {BUCKET}/{FIRST_PATH}.\n"
    assert run("uninstall") == 0
    assert not world.launchd.loaded
    assert run("status") == 1


def test_status_names_the_last_upload_and_fails_when_it_is_late(world: World) -> None:
    run = Terminal(world)
    assert run("install") == 0

    world.agent(uptime=7260, last_sync=NOW - timedelta(seconds=1))
    assert run("status") == 0, run.text
    assert run.said.output == (
        f"Agent up for 2h 1m, replicating {world.deps.store} to {BUCKET}/{FIRST_PATH}.\n"
        "Last upload: 2026-10-21T07:59:59+00:00.\n"
    )
    world.agent(uptime=7260, last_sync=NOW - timedelta(minutes=30))
    assert run("status") == 1
    assert run.said.errors == ["Warning: replication last uploaded 30 minutes ago."]


def test_status_fails_when_uploads_look_fresh_but_new_saves_are_not_copied(world: World) -> None:
    run = Terminal(world)
    assert run("install") == 0

    world.agent(uptime=7260, last_sync=NOW, sync_error=UNREADABLE)

    assert run("status") == 1
    assert run.said.errors == [f"Warning: Litestream cannot copy new saves ({UNREADABLE})."]


def test_off_macos_status_and_uninstall_speak_of_the_foreground_command(world: World) -> None:
    world.deps = replace(world.deps, launchd=False)
    run = Terminal(world)
    assert run("status") == 1
    assert run.said.output == "Nothing replicates. Run `backup run`.\n"

    world.bucket.objects[POINTER] = f"{FIRST_PATH}\n{world.deps.store}\n".encode()
    world.agent(uptime=60, last_sync=NOW)
    with replica.exclusive(world.deps):
        assert run("status") == 0, run.text
        assert run.said.output.startswith("Replication up for 0h 1m, replicating ")
        assert run("uninstall") == 1
        assert "Stop it" in run.text
    assert run("uninstall") == 0
    assert run.said.output == "Deleted the config that held the storage key.\n"


def test_restores_the_replica_to_another_target_and_leaves_replication_alone(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    assert run("install") == 0
    world.replica_copy = store_bytes(tmp_path, "replica", "C1", "C2")
    world.launchd.calls.clear()
    copy = tmp_path / "copy" / DB_FILE

    assert run("restore", target=copy) == 0, run.text

    assert run.said.output == f"Restored {BUCKET}/{FIRST_PATH} to {copy}.\n"
    assert channels(copy) == ["C1", "C2"]
    assert "bootout" not in world.launchd.calls
    assert world.pointer() == [FIRST_PATH, str(world.deps.store)]


def test_restores_a_moment_or_an_earlier_path_and_no_other_folder_of_the_bucket(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    assert run("install") == 0
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")

    at, first = "2026-10-21T10:15:00+03:00", tmp_path / "first"
    assert run("restore", at=at, target=first) == 0
    assert run.said.output == f"Restored {BUCKET}/{FIRST_PATH} as of {at} to {first}.\n"
    timed = world.ran[-1]
    assert timed[timed.index("-timestamp") + 1] == "2026-10-21T07:15:00Z"

    older, second = f"{PREFIX}20261001T000000Z", tmp_path / "second"
    assert run("restore", path=older, target=second) == 0
    assert f'path: "{older}"' in world.restore_configs[-1]
    assert run("restore", path="snapshots/x", target=tmp_path / "third") == 1
    assert run.said.errors == [
        "Error: 'snapshots/x' is not a replica path like replica/teahouse-20261021T080000Z."
    ]


def test_restoring_the_live_store_needs_replace_and_starts_a_new_replica_path(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    assert run("install") == 0
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")
    world.clock = NOW + timedelta(hours=1)
    world.launchd.calls.clear()

    assert run("restore") == 1
    assert "Pass --replace" in run.text
    assert world.launchd.calls == []
    assert run("restore", replace=True) == 0, run.text

    new_path = f"{PREFIX}20261021T090000Z"
    assert run.said.output == (
        f"Restored {BUCKET}/{FIRST_PATH} to {live}.\n"
        f"Replicating to the new path {BUCKET}/{new_path}.\n"
    )
    assert channels(live) == ["C1"]
    assert world.pointer() == [new_path, str(live)]


def test_a_restore_over_the_store_leaves_it_alone_until_launchd_drops_the_old_job(
    world: World, tmp_path: Path
) -> None:
    """While launchd still lists the job, Litestream may still read the store."""
    run = Terminal(world)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    assert run("install") == 0
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")
    world.launchd.exit_takes = 3.0
    while_listed: list[list[str]] = []

    def look_at_the_store(_verb: str) -> None:
        if world.launchd.ending:
            while_listed.append(channels(live))

    world.launchd.before = look_at_the_store

    assert run("restore", replace=True) == 0, run.text

    assert while_listed
    assert all(held == ["C9"] for held in while_listed), while_listed
    assert channels(live) == ["C1"]
    assert world.launchd.loaded


def test_a_restore_moves_the_old_store_aside_with_what_litestream_kept_beside_it(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    assert run("install") == 0
    state = replica.local_state(live)
    state.mkdir()
    _ = (state / "ltx").write_text("old lineage")
    live_rows = dumped_rows(live)
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")

    assert run("restore", replace=True) == 0, run.text

    ending = "before-restore-20261021T080000Z"
    assert dumped_rows(live.with_name(f"{live.name}.{ending}")) == live_rows
    assert (state.with_name(f"{state.name}.{ending}") / "ltx").read_text() == "old lineage"
    assert not state.exists()


def test_a_replica_restore_that_fails_or_proves_bad_leaves_everything_alone(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    assert run("install") == 0
    before = {path.name: path.read_bytes() for path in live.parent.iterdir()}
    world.launchd.calls.clear()
    world.restore_reply = Ran(1, "error: no snapshots available")
    assert run("restore", replace=True) == 1
    assert run.said.errors == ["Error: litestream restore failed: error: no snapshots available."]

    world.restore_reply = Ran(0, "")
    world.replica_copy = b"not a database" * 500
    assert run("restore", replace=True) == 1
    assert run.said.errors[0].startswith(
        f"Error: refusing {BUCKET}/{FIRST_PATH}: not a SQLite database"
    )
    assert "bootout" not in world.launchd.calls
    assert {path.name: path.read_bytes() for path in live.parent.iterdir()} == before


def test_a_restore_says_why_the_bucket_gave_no_path(world: World, tmp_path: Path) -> None:
    run = Terminal(world)
    assert run("restore", target=tmp_path / DB_FILE) == 1
    assert run.said.errors == [f"Error: {POINTER} is missing, so there is no replica to restore."]

    world.bucket.fail = AuthRejected("GetObject", "InvalidAccessKeyId")
    assert run("restore", target=tmp_path / DB_FILE) == 1
    assert run.said.errors[0].startswith("Error: the storage rejected the key on GetObject")


def test_a_folder_is_never_replaced_by_a_restored_store(world: World, tmp_path: Path) -> None:
    folder = tmp_path / "notes"
    folder.mkdir()
    copy = gzipped(tmp_path, store_bytes(tmp_path, "copy", "C1"))

    assert Terminal(world)("restore", file=copy, target=folder, replace=True) == 1

    assert folder.is_dir()


def test_replication_stays_on_the_real_store_when_a_command_names_another(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    assert run("install") == 0
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    seed_channels(scratch, "C7")
    elsewhere = Terminal(world, scratch)
    world.launchd.calls.clear()

    assert elsewhere("install") == 1
    assert elsewhere("uninstall") == 1
    assert elsewhere.said.errors == [
        f"Error: replication runs only for {world.deps.store}. Drill with "
        + "a `backup` restore with a `target` path instead."
    ]
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")
    assert elsewhere("restore", replace=True) == 0, elsewhere.text
    assert channels(scratch / DB_FILE) == ["C1"]
    assert world.launchd.calls == []
    assert world.pointer() == [FIRST_PATH, str(world.deps.store)]


def test_a_restore_names_a_path_that_holds_another_store_and_asks_for_it(
    world: World, tmp_path: Path
) -> None:
    older, scratch = f"{PREFIX}20261001T000000Z", tmp_path / "scratch" / DB_FILE
    world.bucket.objects[POINTER] = f"{older}\n{scratch}\n".encode()
    run = Terminal(world)
    assert run("restore", target=tmp_path / "copy" / DB_FILE) == 1
    assert run.said.errors == [
        f"Error: {POINTER} names {older} for {scratch}, not {world.deps.store}. "
        + "Pass its `path` to restore it anyway."
    ]


def _backup_of(world: World, runtime: Runtime) -> tuple[bytes, bytes, bool, bool, list[str]]:
    return (
        runtime.config.read_bytes(),
        runtime.plist.read_bytes(),
        runtime.hold.exists(),
        world.launchd.loaded,
        world.pointer(),
    )


@pytest.mark.parametrize("launchd", [True, False])
def test_one_backup_folder_refuses_a_second_store(
    world: World, tmp_path: Path, *, launchd: bool
) -> None:
    """Otherwise the first store's backup would end without a word."""
    assert Terminal(world)("install") == 0
    first = world.deps
    before = _backup_of(world, first.runtime)
    second = tmp_path / "second"
    second.mkdir()
    seed_channels(second, "C7")
    world.deps = replace(first, settings=replace(first.settings, data_dir=second), launchd=launchd)
    copy = gzipped(tmp_path, store_bytes(tmp_path, "copy", "C1"))
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")
    refused = Terminal(world)

    for asked in (
        partial(refused, "install"),
        partial(refused, "restore", file=copy, replace=True),
        partial(refused, "restore", path=FIRST_PATH, replace=True),
    ):
        assert asked() == 1
        assert f"belongs to {first.store}" in refused.text

    assert channels(second / DB_FILE) == ["C7"]
    assert _backup_of(world, first.runtime) == before


@pytest.mark.parametrize("plist", ["kept", "gone"])
def test_a_write_to_a_second_store_never_takes_the_first_ones_backup_folder(
    world: World, tmp_path: Path, *, plist: str
) -> None:
    assert Terminal(world)("install") == 0
    first = world.deps
    config = first.runtime.config.read_bytes()
    world.launchd.loaded = False
    if plist == "gone":
        first.runtime.plist.unlink()
    second = replace(first, settings=replace(first.settings, data_dir=tmp_path / "second"))

    check_after_write(second.settings.data_dir, second)

    assert "is not replicating" in world.logged[-1]
    assert f"belongs to {first.store}" in world.logged[-1]
    assert first.runtime.config.read_bytes() == config
    assert not world.launchd.loaded
    assert world.pointer() == [FIRST_PATH, str(first.store)]


def test_a_restore_refused_after_the_agent_stopped_resumes_replication(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    assert run("install") == 0
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")
    before = dumped_rows(live)
    aside = live.with_name(f"{live.name}.before-restore-20261021T080000Z")

    def take_the_aside_name(verb: str) -> None:
        if verb == "bootout" and not aside.exists():
            _ = aside.write_bytes(b"x")

    world.launchd.before = take_the_aside_name

    assert run("restore", replace=True) == 1
    assert f"{aside.name} exists" in run.text
    assert aside.read_bytes() == b"x"
    assert dumped_rows(live) == before
    assert world.launchd.loaded
    assert not world.deps.runtime.hold.exists()
    assert world.pointer() == [FIRST_PATH, str(live)]


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("storage", ["refuses the write", "stops answering"])
def test_a_refused_pointer_write_keeps_the_old_store_and_its_backup(
    world: World, tmp_path: Path, *, source: str, storage: str
) -> None:
    """The regression in v0.3.0: the pointer was written after the swap, so a refusal came when the
    store was already replaced, and left replication held."""
    run = Terminal(world)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    assert run("install") == 0
    world.replica_copy = store_bytes(tmp_path, "copy", "C1")
    given = restore_from(source, world, folder=tmp_path)
    rows, backup = dumped_rows(live), _backup_of(world, world.deps.runtime)
    refusal: StorageError = AuthRejected("PutObject", "AccessDenied")
    if storage == "stops answering":
        refusal = Unavailable("PutObject", "ConnectTimeoutError")

        def stop_answering(operation: str) -> None:
            if operation == "put":
                world.bucket.fail = refusal

        world.bucket.before = stop_answering
    world.bucket.refuse["put"] = refusal

    assert run("restore", replace=True, **given) == 1

    assert "The store is unchanged." in run.said.errors[0]
    warned = "resumed on the path it had" in run.text
    assert warned == (storage == "stops answering")
    assert dumped_rows(live) == rows
    assert not list(live.parent.glob("*.before-restore-*"))
    assert _backup_of(world, world.deps.runtime) == backup
    assert world.launchd.loaded


@pytest.mark.parametrize("path", ["", "snapshots/x", f"{PREFIX}latest", f"{FIRST_PATH}/../x"])
def test_a_malformed_path_is_refused_before_anything_is_created(
    world: World, tmp_path: Path, *, path: str
) -> None:
    """Bug: the folder for the restored file was made before the path was read."""
    run = Terminal(world)
    folder = tmp_path / "new folder"

    assert run("restore", path=path, target=folder / DB_FILE) == 1
    assert "is not a replica path" in run.text
    assert run("restore", path=path, replace=True) == 1
    assert "is not a replica path" in run.text

    assert not folder.exists()
    assert not world.deps.runtime.root.exists()


def test_a_restore_into_the_store_waits_for_the_foreground_command_to_stop(
    world: World, tmp_path: Path
) -> None:
    world.deps = replace(world.deps, launchd=False)
    live = world.deps.store
    seed_channels(live.parent, "C9")
    copy = gzipped(tmp_path, store_bytes(tmp_path, "copy", "C1"))
    run = Terminal(world)

    with replica.exclusive(world.deps):
        assert run("restore", file=copy, replace=True) == 1
        assert "Stop it" in run.text
        assert channels(live) == ["C9"]
    assert run("restore", file=copy, replace=True) == 0, run.text

    assert channels(live) == ["C1"]
    assert run.said.output.endswith("Start `backup run` to replicate it to a new path.\n")


def _open_wal_store(live: Path) -> sqlite3.Connection:
    """A WAL-mode store with committed rows and a writer left open, so its -wal and -shm still
    exist when restore moves the store."""
    writer = sqlite3.connect(live, isolation_level=None)
    _ = writer.execute("PRAGMA journal_mode=WAL")
    _ = writer.execute("PRAGMA wal_autocheckpoint=0")
    _ = writer.execute("CREATE TABLE t (x)")
    _ = writer.execute("INSERT INTO t VALUES (1), (2), (3)")
    return writer


def test_the_moved_aside_store_keeps_its_rows_and_its_sidecars_under_the_names_sqlite_reads(
    world: World, tmp_path: Path
) -> None:
    """SQLite finds a database's WAL and shared memory by appending -wal and -shm to the
    database's own name, so the aside sidecars must be named from the aside store."""
    run = Terminal(world)
    live = world.deps.store
    assert run("install") == 0
    writer = _open_wal_store(live)
    world.replica_copy = store_bytes(tmp_path, "replica", "C1")
    world.clock = NOW + timedelta(hours=1)
    assert live.with_name(live.name + "-shm").exists()

    assert run("restore", replace=True) == 0, run.text
    writer.close()

    aside = live.with_name(f"{DB_FILE}.before-restore-20261021T090000Z")
    for suffix in ("-wal", "-shm"):
        assert aside.with_name(aside.name + suffix).exists()
        assert not live.with_name(f"{DB_FILE}{suffix}.before-restore-20261021T090000Z").exists()
    with closing(sqlite3.connect(aside)) as kept:
        assert kept.execute("SELECT x FROM t ORDER BY x").fetchall() == [(1,), (2,), (3,)]


@pytest.mark.parametrize(
    ("given", "refused"),
    [
        (
            {"operation": "restore", "at": "2026-10-21T10:00:00Z", "key": "latest.gz"},
            "Value error, Replica time and path cannot be combined with a snapshot.",
        ),
        (
            {"operation": "restore", "at": "2026-10-21T10:00:00"},
            "Input should have timezone info",
        ),
        (
            {"operation": "restore", "key": "latest.gz", "file": "/copy.gz"},
            "Value error, Choose a snapshot key or a local file, not both.",
        ),
        (
            {"operation": "status", "replace": True},
            "Value error, Restore options require operation restore.",
        ),
    ],
)
def test_options_that_contradict_each_other_are_refused(
    given: dict[str, object], refused: str
) -> None:
    with pytest.raises(ValidationError) as wrong:
        _ = BackupInput.model_validate_json(json.dumps(given))
    assert [error["msg"] for error in wrong.value.errors()] == [refused]
