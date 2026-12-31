"""The backup plan: one command sets up the pinned Litestream and keeps one store replicating, a
stopped or stalled replica is never silent, and a replica path never takes in a second store."""

import socket
import stat
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from returns.result import Failure, Success

from lazar_library import replica
from lazar_library.object_storage import AuthRejected, MissingSettings
from lazar_library.replica_domain import (
    AgentFailed,
    Archive,
    BadPointer,
    Busy,
    ChecksumMismatch,
    NoBackgroundJob,
    NoRelease,
    Ran,
    ReplicaPath,
    RestoreFailed,
    Runtime,
    SocketTooLong,
    describe,
)
from lazar_library.replica_health import UPLOAD_LIMIT, check_after_write, health
from tests.backup_world import (
    BINARY_BYTES,
    FIRST_PATH,
    NOW,
    POINTER,
    PREFIX,
    SIGNING_KEY,
    UNREADABLE,
    FakeLaunchd,
    World,
    make_world,
)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    yield from make_world(tmp_path)


def test_installs_a_verified_binary_a_private_config_and_a_loaded_agent(world: World) -> None:
    runtime = world.deps.runtime

    assert replica.install(world.deps) == Success(FIRST_PATH)

    assert runtime.binary.read_bytes() == BINARY_BYTES
    assert runtime.binary.stat().st_mode & stat.S_IXUSR
    assert stat.S_IMODE(runtime.root.stat().st_mode) == 0o700
    assert stat.S_IMODE(runtime.config.stat().st_mode) == 0o600
    assert f'secret-access-key: "{SIGNING_KEY}"' in runtime.config.read_text()
    assert SIGNING_KEY.encode() not in runtime.plist.read_bytes()
    assert world.launchd.loaded


def test_a_second_install_reloads_the_agent_on_the_same_path_with_no_download(
    world: World,
) -> None:
    _ = replica.install(world.deps).unwrap()
    world.launchd.calls.clear()
    world.clock = NOW + timedelta(days=1)

    assert replica.install(world.deps) == Success(FIRST_PATH)

    assert world.pointer() == [FIRST_PATH, str(world.deps.store)]
    assert world.downloads == 1
    assert world.launchd.calls == ["print", "bootout", "print", "bootstrap"]


def test_refuses_a_download_that_does_not_match_the_pinned_hash(world: World) -> None:
    pinned = replace(world.deps, archive=Archive("https://example.test/x", "0" * 64))

    refused = replica.install(pinned)

    assert isinstance(refused, Failure)
    error = refused.failure()
    assert isinstance(error, ChecksumMismatch)
    assert error.expected == "0" * 64
    assert not world.deps.runtime.binary.exists()
    assert not world.launchd.loaded
    assert POINTER not in world.bucket.objects


def test_a_computer_litestream_has_no_build_for_is_told_so(world: World) -> None:
    assert replica.install(replace(world.deps, archive=None)) == Failure(NoRelease())
    assert "has no build for" in describe(NoRelease())


def test_names_missing_settings_a_rejected_key_and_a_bad_pointer(world: World) -> None:
    keyless = replace(world.deps, access=lambda: Failure(MissingSettings(("S3_REGION",))))
    assert replica.install(keyless) == Failure(MissingSettings(("S3_REGION",)))

    world.bucket.fail = AuthRejected("GetObject", "InvalidAccessKeyId")
    assert replica.install(world.deps) == Failure(world.bucket.fail)
    assert not world.launchd.loaded

    world.bucket.fail = None
    world.bucket.objects[POINTER] = f"snapshots/../elsewhere\n{world.deps.store}\n".encode()
    refused = BadPointer("snapshots/../elsewhere", PREFIX)
    assert replica.install(world.deps) == Failure(refused)
    assert describe(refused) == (
        "'snapshots/../elsewhere' is not a replica path like replica/teahouse-20261021T080000Z"
    )


def test_a_failed_bootstrap_retries_then_names_launchctl(world: World) -> None:
    world.launchd.refuse["bootstrap"] = Ran(5, "Bootstrap failed: 5: Input/output error")

    failed = replica.install(world.deps)

    assert failed == Failure(
        AgentFailed("launchctl bootstrap", "Bootstrap failed: 5: Input/output error")
    )
    assert world.launchd.calls.count("bootstrap") == 11


EXIT_TIMES = [quarter / 4 for quarter in range(141)]
"""Every time from 0 to 35 seconds, in quarter seconds, that the old process may take to end."""


def test_stop_succeeds_exactly_when_launchd_drops_the_job_within_30_seconds(world: World) -> None:
    """A bounded check of the rule that stop returns only once launchd no longer lists the job,
    and fails once it still does about 30 seconds after the bootout. On macOS 15.8.3 the job stays
    listed for up to 5 seconds after bootout answers 0."""
    for exit_takes in EXIT_TIMES:
        launchd = FakeLaunchd()
        launchd.loaded = True
        launchd.exit_takes = exit_takes
        stopped = replica.stop(replace(world.deps, launchctl=launchd, sleep=launchd.sleep))
        if exit_takes <= 30:
            assert stopped == Success(None), exit_takes
            assert not launchd.listed, exit_takes
        else:
            refused = AgentFailed(
                "launchctl bootout", "launchd still lists the job 30 seconds later"
            )
            assert stopped == Failure(refused), exit_takes
            assert launchd.clock >= 30, exit_takes


def test_a_refused_bootout_fails_once_the_job_is_still_listed_30_seconds_later(
    world: World,
) -> None:
    world.launchd.loaded = True
    world.launchd.refuse["bootout"] = Ran(5, "Boot-out failed: 5: Input/output error")

    stopped = replica.stop(world.deps)

    assert stopped == Failure(
        AgentFailed("launchctl bootout", "Boot-out failed: 5: Input/output error")
    )
    assert world.launchd.listed
    assert world.launchd.clock >= 30


def test_an_install_over_a_running_job_starts_a_new_one_after_the_old_one_ends(
    world: World,
) -> None:
    """Before this, the install took the still listed, dying job for the new one, and then no
    backup ran."""
    _ = replica.install(world.deps).unwrap()
    world.launchd.exit_takes = 1.5

    assert replica.install(world.deps) == Success(FIRST_PATH)

    assert world.launchd.loaded


def test_uninstall_returns_once_launchd_no_longer_lists_the_job(world: World) -> None:
    _ = replica.install(world.deps).unwrap()
    world.launchd.exit_takes = 4.0

    assert replica.uninstall(world.deps) == Success(None)

    assert not world.launchd.listed


def test_uninstall_deletes_the_key_and_a_reinstall_continues_the_same_path(world: World) -> None:
    _ = replica.install(world.deps).unwrap()

    assert replica.uninstall(world.deps) == Success(None)

    runtime = world.deps.runtime
    assert not world.launchd.loaded
    assert not runtime.plist.exists()
    assert runtime.binary.exists()
    for left in runtime.root.iterdir():
        assert SIGNING_KEY.encode() not in left.read_bytes(), left
    assert replica.uninstall(world.deps) == Success(None)

    world.clock = NOW + timedelta(days=1)
    assert replica.install(world.deps) == Success(FIRST_PATH)


def test_after_a_write_installs_a_missing_agent_and_warns_only_when_uploads_stall(
    world: World, tmp_path: Path
) -> None:
    live = world.deps.settings.data_dir
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    check_after_write(scratch, world.deps)
    assert world.launchd.calls == []

    check_after_write(live, world.deps)
    assert world.logged == ["Installed and started the replication agent."]
    assert world.launchd.loaded

    world.launchd.loaded = False
    check_after_write(live, world.deps)
    assert world.logged[-1] == "Started the replication agent."

    world.logged.clear()
    world.agent(uptime=30, last_sync=None)
    check_after_write(live, world.deps)
    world.agent(uptime=3600, last_sync=NOW - timedelta(seconds=2))
    check_after_write(live, world.deps)
    assert world.logged == []

    world.agent(uptime=3600, last_sync=NOW - UPLOAD_LIMIT - timedelta(minutes=2))
    check_after_write(live, world.deps)
    world.agent(uptime=600, last_sync=None)
    check_after_write(live, world.deps)
    world.agent(uptime=600, last_sync=NOW, sync_error=UNREADABLE)
    check_after_write(live, world.deps)
    world.replies.clear()
    check_after_write(live, world.deps)
    log = world.deps.runtime.log
    assert world.logged == [
        f"Warning: replication last uploaded 7 minutes ago. See {log}, or run `backup install`.",
        "Warning: replication has uploaded nothing in the 10 minutes it has run. "
        + f"See {log}, or run `backup install`.",
        f"Warning: Litestream cannot copy new saves ({UNREADABLE}). "
        + f"See {log}, or run `backup install`.",
        "Warning: replication is running but did not answer (no reply). "
        + f"See {log}, or run `backup status`.",
    ]


def test_after_a_write_warns_when_the_agent_cannot_be_installed(world: World) -> None:
    offline = replace(world.deps, download=lambda _url, _target: Failure("ConnectionError: off"))

    check_after_write(offline.settings.data_dir, offline)

    assert world.logged == [
        "Warning: the store is not replicating, because downloading Litestream from "
        + "https://example.test/litestream.tar.gz failed: ConnectionError: off."
    ]


def test_off_macos_a_write_names_the_foreground_command_and_starts_nothing(world: World) -> None:
    linux = replace(world.deps, launchd=False)

    check_after_write(linux.settings.data_dir, linux)

    assert replica.install(linux) == Failure(NoBackgroundJob())
    assert world.launchd.calls == []
    assert world.bucket.objects == {}
    assert world.logged == [
        "Warning: the store is not replicating, because `backup run` is not running."
    ]


def test_restores_through_a_config_that_is_gone_afterwards(world: World, tmp_path: Path) -> None:
    path = ReplicaPath(FIRST_PATH)
    output = tmp_path / "restored.sqlite3"

    assert replica.restore(world.deps, path, output=output, at=None) == Success(None)
    at = datetime(2026, 10, 21, 11, 30, tzinfo=UTC) + timedelta(hours=3)
    world.restore_reply = Ran(1, "level=INFO msg=start\nerror: no snapshots available\n")
    failed = replica.restore(world.deps, path, output=output, at=at)

    assert failed == Failure(RestoreFailed("error: no snapshots available"))
    latest, timed = world.ran
    assert latest[:2] == [str(world.deps.runtime.binary), "restore"]
    assert latest[-3:] == ["-o", str(output), str(world.deps.store)]
    assert "-timestamp" not in latest
    assert timed[timed.index("-timestamp") + 1] == "2026-10-21T14:30:00Z"
    assert SIGNING_KEY not in " ".join((*latest, *timed))
    assert [left.name for left in world.deps.runtime.root.iterdir()] == [
        world.deps.runtime.binary.name
    ]


@pytest.fixture
def control_socket() -> Iterator[tuple[Path, dict[str, bytes]]]:
    """A Unix socket under /tmp, for the same reason as `world`."""
    replies: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ll-") as root:
        path = Path(root) / "litestream.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen()

        def serve() -> None:
            while True:
                try:
                    connection, _ = server.accept()
                except OSError:
                    return
                with connection:
                    route = connection.recv(4096).split(b" ")[1].decode()
                    body = replies.get(route)
                    status = b"200 OK" if body is not None else b"404 Not Found"
                    connection.sendall(b"HTTP/1.0 " + status + b"\r\n\r\n" + (body or b""))

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield path, replies
        finally:
            server.close()


def test_reads_health_from_the_control_socket_for_this_store_only(
    world: World, control_socket: tuple[Path, dict[str, bytes]]
) -> None:
    path, replies = control_socket
    settings = replace(world.deps.settings, runtime=Runtime(path.parent, path.parent, "label"))
    socketed = replica.Dependencies(settings=settings, access=world.deps.access)
    assert socketed.runtime.socket == path
    replies["/info"] = b'{"version": "0.5.17", "pid": 1, "uptime_seconds": 90}'
    elsewhere = b'{"path": "/elsewhere.db", "status": "replicating"}'
    replies["/list"] = (
        b'{"databases": ['
        + elsewhere
        + b', {"path": "'
        + str(socketed.store).encode()
        + b'", "status": "replicating", "last_sync_at": "2026-10-21T10:37:08.346117+03:00"}]}'
    )

    replies["/debug/sync-status"] = (
        b'{"databases": ['
        + b'{"path": "/elsewhere.db", "active": false, "error": "disk I/O error"}'
        + b', {"path": "'
        + str(socketed.store).encode()
        + b'", "active": false, "operation": "sync", "phase": "update_metrics"}]}'
    )

    found = health(socketed)

    assert isinstance(found, Success)
    state = found.unwrap()
    assert state.uptime == timedelta(seconds=90)
    assert state.last_upload == datetime(2026, 10, 21, 7, 37, 8, 346117, tzinfo=UTC)
    assert state.sync_error is None
    replies["/list"] = b'{"databases": [' + elsewhere + b"]}"
    assert health(socketed) == Failure(f"it does not replicate {socketed.store}")
    del replies["/list"]
    missing = health(socketed)
    assert isinstance(missing, Failure)
    assert "404" in missing.failure()


def test_refuses_a_runtime_whose_socket_path_macos_cannot_bind(world: World) -> None:
    deep = replace(world.deps.runtime, root=world.deps.runtime.root / ("x" * 90))
    settings = replace(world.deps.settings, runtime=deep)

    refused = replica.install(replace(world.deps, settings=settings))

    assert refused == Failure(SocketTooLong(deep.socket))
    assert not deep.root.exists()


def test_a_hold_keeps_writes_from_restarting_the_agent_until_install(world: World) -> None:
    live = world.deps.settings.data_dir
    _ = replica.install(world.deps).unwrap()
    assert replica.uninstall(world.deps) == Success(None)
    world.launchd.calls.clear()

    check_after_write(live, world.deps)

    assert world.launchd.calls == ["print"]
    assert world.logged == [
        "Warning: the store is not replicating, because `backup uninstall` turned replication "
        + "off. Run `backup install`."
    ]
    assert replica.install(world.deps).unwrap() == FIRST_PATH
    world.logged.clear()
    world.launchd.loaded = False
    check_after_write(live, world.deps)
    assert world.logged == ["Started the replication agent."]


def test_the_foreground_command_and_the_background_job_never_run_together(world: World) -> None:
    _ = replica.install(world.deps).unwrap()
    assert replica.run(world.deps) == Failure(Busy("the background job"))
    assert world.became == []

    linux = replace(world.deps, launchd=False)
    with replica.exclusive(linux):
        assert replica.foreground_running(linux)
        refused = replica.run(linux)
    assert isinstance(refused, Failure) and isinstance(refused.failure(), Busy)
    assert world.became == []
    assert not replica.foreground_running(linux)
