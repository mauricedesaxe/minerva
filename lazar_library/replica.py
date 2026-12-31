"""Replicate a store to S3 storage continuously with Litestream.

`install` keeps Litestream running as a launchd agent, on macOS only. `run` replicates in the
foreground, so any service manager can keep it. Both download the pinned Litestream release,
verify it and write its config. From then on Litestream uploads every committed change within a
second or two and takes a daily snapshot. Other programs using the store need no change, because
Litestream reads it like any other client. `lazar_library.replica_health` watches it.

A replica path holds the history of one file. Litestream continuing a path under another file
mixes the two histories without an error. So a path is continued only while three things agree:
the pointer object in the bucket, this computer's own record of what it replicated, and the store.
Anything else starts a new path. A restore into the store writes the pointer to a new path first,
then erases the record, and only then replaces the store.
"""

import fcntl
import hashlib
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import requests
from returns.result import Failure, Result, Success

from lazar_library.environment import inherited_with
from lazar_library.object_storage import (
    Bucket,
    MissingSettings,
    ObjectBucket,
    ObjectMissing,
    StorageAccess,
    bucket_operations,
    connect,
)
from lazar_library.replica_domain import (
    NO_OTHER_ENDPOINT,
    RELEASES,
    SOCKET_LIMIT,
    AgentFailed,
    AnotherStore,
    Archive,
    Busy,
    ChecksumMismatch,
    DownloadFailed,
    NoBackgroundJob,
    NoRelease,
    Pointer,
    Ran,
    ReplicaError,
    ReplicaPath,
    ReplicaSettings,
    RestoreFailed,
    Runtime,
    SocketTooLong,
    configured,
    parse_path,
    parse_pointer,
    render_config,
    render_plist,
    replicate_command,
)

LAUNCHCTL = "/bin/launchctl"
_STOP_WAIT = 30.0
"""Seconds `stop` waits for launchd to drop the job. On macOS 15 launchd ended a job that ignored
the stop after 5 seconds, so this leaves room for a slow computer, not for a stuck job."""
_STOP_LOOK = 0.5
FOREGROUND = "`backup run`"
_STAMP = "%Y%m%dT%H%M%SZ"


def _download(url: str, target: Path) -> Result[None, str]:
    try:
        with requests.get(url, timeout=120, stream=True) as response, target.open("wb") as out:
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=1 << 20):
                _ = out.write(chunk)
    except (requests.RequestException, OSError) as error:
        target.unlink(missing_ok=True)
        return Failure(f"{type(error).__name__}: {error}")
    return Success(None)


def _run_binary(argv: Sequence[str]) -> Ran:
    done = subprocess.run(  # noqa: S603  # Internal arguments.
        argv, capture_output=True, text=True, check=False, env=inherited_with(NO_OTHER_ENDPOINT)
    )
    return Ran(done.returncode, (done.stderr or done.stdout).strip())


def _stderr(message: str) -> None:
    _ = sys.stderr.write(f"{message}\n")
    _ = sys.stderr.flush()


@dataclass(frozen=True)
class Dependencies:
    settings: ReplicaSettings
    access: Callable[[], Result[StorageAccess, MissingSettings]]
    """Read when a key is needed, so a rotated one is picked up and a check needs none."""
    launchd: bool = field(default_factory=lambda: sys.platform == "darwin")
    uid: int = field(default_factory=os.getuid)
    launchctl: Callable[[Sequence[str]], Ran] = field(
        default=lambda argv: _run_binary([LAUNCHCTL, *argv])
    )
    run_binary: Callable[[Sequence[str]], Ran] = field(default=_run_binary)
    become: Callable[[Sequence[str]], None] = field(
        default=lambda argv: os.execve(  # noqa: S606  # Internal arguments.
            argv[0], [*argv], inherited_with(NO_OTHER_ENDPOINT)
        )
    )
    """Turn this process into the command, so the signals of a service manager reach it."""
    download: Callable[[str, Path], Result[None, str]] = field(default=_download)
    bucket: Callable[[StorageAccess, Bucket], ObjectBucket] = field(
        default=lambda access, name: bucket_operations(connect(access), name)
    )
    query: Callable[[Path, str], Result[bytes, str]] = field(
        default=lambda path, route: _get(path, route)
    )
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    sleep: Callable[[float], None] = field(default=time.sleep)
    archive: Archive | None = field(
        default_factory=lambda: RELEASES.get((sys.platform, platform.machine()))
    )
    log: Callable[[str], None] = field(default=_stderr)

    @property
    def runtime(self) -> Runtime:
        return self.settings.runtime

    @property
    def store(self) -> Path:
        return self.settings.store


@dataclass(frozen=True)
class Prepared:
    """All a start needs from the network, so what follows it can fail only on this computer."""

    path: ReplicaPath
    access: StorageAccess


def install(deps: Dependencies) -> Result[ReplicaPath, ReplicaError]:
    """Make the agent replicate the store, and return the replica path it uploads to.

    Safe to rerun: it reuses a verified binary and the current replica path, rewrites the config
    (picking up rotated keys), and reloads a running agent."""
    if not deps.launchd:
        return Failure(NoBackgroundJob())
    return prepare(deps, anew=False).bind(lambda ready: start(deps, ready))


def start(deps: Dependencies, ready: Prepared) -> Result[ReplicaPath, ReplicaError]:
    """Run the agent on a prepared path, and lift the hold."""

    def lift(_: None) -> ReplicaPath:
        deps.runtime.hold.unlink(missing_ok=True)
        return ready.path

    return _write_agent(deps, ready).map(lift)


def reload(deps: Dependencies) -> Result[None, ReplicaError]:
    """Run a stopped agent again as its files describe it, and lift the hold. It asks the bucket
    nothing, so it works while the storage does not answer."""
    if not (deps.runtime.plist.is_file() and deps.runtime.config.is_file()):
        return Failure(AgentFailed("reloading the agent", "it was not installed"))
    return load_agent(deps).map(lambda _: deps.runtime.hold.unlink(missing_ok=True))


def run(deps: Dependencies) -> Result[None, ReplicaError]:
    """Replicate in the foreground until stopped. On success this process has become Litestream
    and nothing returns."""
    with exclusive(deps) as lock:
        if lock is None:
            return Failure(Busy(f"another {FOREGROUND} or a restore"))
        if agent_loaded(deps):
            return Failure(Busy("the background job"))
        prepared = prepare(deps, anew=False)
        if isinstance(prepared, Failure):
            return prepared
        ready = prepared.unwrap()
        _configure(deps, ready)
        deps.runtime.hold.unlink(missing_ok=True)
        deps.log(f"Replicating {deps.store} to {deps.settings.bucket}/{ready.path}.")
        # The lock then lasts exactly as long as Litestream does, however it ends.
        _ = fcntl.fcntl(lock, fcntl.F_SETFD, 0)
        try:
            deps.become(replicate_command(deps.runtime))
        except OSError as error:
            return Failure(AgentFailed("litestream replicate", str(error)))
    return Success(None)


def prepare(deps: Dependencies, *, anew: bool) -> Result[Prepared, ReplicaError]:
    """Fetch what a start needs, and point the bucket at the current path, or `anew` at a new one.
    The agent and this computer's record stay as they are, so after a failure the store can go on
    with the path it had."""
    if len(os.fsencode(deps.runtime.socket)) > SOCKET_LIMIT:
        return Failure(SocketTooLong(deps.runtime.socket))
    found = deps.access()
    if isinstance(found, Failure):
        return Failure(found.failure())
    access = found.unwrap()
    bucket = deps.bucket(access, deps.settings.bucket)
    return (
        ensure_binary(deps)
        .bind(lambda _: _choose_path(deps, bucket, anew=anew))
        .map(lambda path: Prepared(path, access))
    )


@contextmanager
def exclusive(deps: Dependencies) -> Generator[int | None]:
    """The lock that keeps `run` and a restore into the store apart, or None if one holds it."""
    _private_dir(deps.runtime.root)
    with deps.runtime.lock.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        yield lock.fileno()


def foreground_running(deps: Dependencies) -> bool:
    if not deps.runtime.lock.is_file():
        return False
    with deps.runtime.lock.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def another_store(deps: Dependencies) -> AnotherStore | None:
    """One runtime dir replicates one store. Taking it over would end the other store's backup
    without a word."""
    if not deps.runtime.config.is_file():
        return None
    found = replicated(deps)
    if found is None or found.store == str(deps.store):
        return None
    return AnotherStore(found.store, deps.runtime.root)


def hold(deps: Dependencies, reason: str) -> None:
    """Keep `check_after_write` from starting the agent until the next `install` or `run`."""
    _private_dir(deps.runtime.root)
    _write_private(deps.runtime.hold, f"{reason}\n")


def ensure_binary(deps: Dependencies) -> Result[Path, ReplicaError]:
    """Download and verify the pinned release once. The binary appears only by an atomic rename
    after its archive matched the pinned sha256, so an existing file was verified."""
    binary = deps.runtime.binary
    if binary.is_file():
        return Success(binary)
    if deps.archive is None:
        return Failure(NoRelease())
    _private_dir(deps.runtime.root)
    with TemporaryDirectory(dir=deps.runtime.root, prefix=".download-") as work:
        archive = Path(work) / "litestream.tar.gz"
        fetched = deps.download(deps.archive.url, archive)
        if isinstance(fetched, Failure):
            return Failure(DownloadFailed(deps.archive.url, fetched.failure()))
        with archive.open("rb") as source:
            actual = hashlib.file_digest(source, "sha256").hexdigest()
        if actual != deps.archive.sha256:
            return Failure(ChecksumMismatch(deps.archive.sha256, actual))
        staged = Path(work) / "litestream"
        unpacked = _unpack_binary(archive, staged)
        if isinstance(unpacked, Failure):
            return unpacked
        staged.chmod(0o755)
        _ = staged.replace(binary)
    return Success(binary)


def _unpack_binary(archive: Path, target: Path) -> Result[Path, ReplicaError]:
    """Read the one member by name, so no path inside the archive decides where bytes land."""
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            member = bundle.extractfile("litestream")
            if member is None:
                return Failure(DownloadFailed(str(archive), "the litestream member is not a file"))
            with member, target.open("wb") as out:
                while chunk := member.read(1 << 20):
                    _ = out.write(chunk)
    except (tarfile.TarError, KeyError) as error:
        return Failure(DownloadFailed(str(archive), f"{type(error).__name__}: {error}"))
    return Success(target)


def read_pointer(
    bucket: ObjectBucket, settings: ReplicaSettings
) -> Result[Pointer | None, ReplicaError]:
    """What the pointer object names, or None before the first install."""
    with TemporaryDirectory(prefix="lazar-library-") as work:
        pointer = Path(work) / "CURRENT"
        fetched = bucket.get_file(settings.pointer, pointer)
        if isinstance(fetched, Failure):
            error = fetched.failure()
            return Success(None) if isinstance(error, ObjectMissing) else Failure(error)
        text = pointer.read_text(errors="replace")
    return parse_pointer(text, path_prefix=settings.path_prefix)


def replicated(deps: Dependencies) -> Pointer | None:
    """This computer's own record of the path and store it last replicated: the config, or what
    `uninstall` kept of it."""
    prefix = deps.settings.path_prefix
    if deps.runtime.config.is_file():
        found = configured(deps.runtime.config.read_text())
        if found is None:
            return None
        path, store = found
        return parse_path(path, path_prefix=prefix).map(lambda p: Pointer(p, store)).value_or(None)
    if deps.runtime.last_path.is_file():
        kept = deps.runtime.last_path.read_text()
        return parse_pointer(kept, path_prefix=prefix).value_or(None)
    return None


def _choose_path(
    deps: Dependencies, bucket: ObjectBucket, *, anew: bool
) -> Result[ReplicaPath, ReplicaError]:
    """Continue the current path only if this computer replicated this store to it, and not `anew`.
    The store's name alone proves nothing: two computers can keep a store in the same place."""
    found = read_pointer(bucket, deps.settings)
    if isinstance(found, Failure):
        return found
    current = found.unwrap()
    if current is not None and not anew:
        ours = Pointer(current.path, str(deps.store))
        if current == ours == replicated(deps):
            return Success(current.path)
    return _start_path(deps, bucket, after=current)


def _start_path(
    deps: Dependencies, bucket: ObjectBucket, *, after: Pointer | None
) -> Result[ReplicaPath, ReplicaError]:
    """Name a path later than the current one, even within the same second or after the clock was
    set back, so a new history never lands in an old one."""
    moment = deps.now().astimezone(UTC).replace(microsecond=0)
    prefix = deps.settings.path_prefix
    if after is not None:
        last = datetime.strptime(after.path.removeprefix(prefix), _STAMP).replace(tzinfo=UTC)
        moment = max(moment, last + timedelta(seconds=1))
    path = ReplicaPath(f"{prefix}{moment:{_STAMP}}")
    with TemporaryDirectory(prefix="lazar-library-") as work:
        pointer = Path(work) / "CURRENT"
        _ = pointer.write_text(Pointer(path, str(deps.store)).render())
        put = bucket.put_file(deps.settings.pointer, pointer, "text/plain")
    return put.map(lambda _: path).alt(lambda error: error)


def _write_agent(deps: Dependencies, ready: Prepared) -> Result[None, ReplicaError]:
    stopped = stop(deps)
    if isinstance(stopped, Failure):
        return stopped
    _configure(deps, ready)
    deps.runtime.agents.mkdir(parents=True, exist_ok=True)
    _ = deps.runtime.plist.write_bytes(render_plist(deps.runtime, endpoint=ready.access.endpoint))
    return load_agent(deps)


def _configure(deps: Dependencies, ready: Prepared) -> None:
    """Write the config, once nothing replicates. Litestream's local files count changes already
    uploaded, so on a path that lacks those it would fail every upload. A new path starts without
    them, from a snapshot."""
    if replicated(deps) != Pointer(ready.path, str(deps.store)):
        shutil.rmtree(local_state(deps.store), ignore_errors=True)
    _write_private(deps.runtime.config, render_config(deps.settings, ready.access, path=ready.path))


def local_state(store: Path) -> Path:
    """The dir Litestream keeps beside a store."""
    return store.parent / f".{store.name}-litestream"


def _private_dir(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as out:
        os.fchmod(out.fileno(), 0o600)
        _ = out.write(text)


def _target(deps: Dependencies) -> str:
    return f"gui/{deps.uid}/{deps.runtime.label}"


def agent_loaded(deps: Dependencies) -> bool:
    return deps.launchd and deps.launchctl(["print", _target(deps)]).returncode == 0


def load_agent(deps: Dependencies) -> Result[None, ReplicaError]:
    """launchd can still be tearing down a just-unloaded agent, so bootstrap retries briefly."""
    argv = ["bootstrap", f"gui/{deps.uid}", str(deps.runtime.plist)]
    ran = deps.launchctl(argv)
    for _ in range(10):
        if ran.returncode == 0 or agent_loaded(deps):
            return Success(None)
        deps.sleep(0.5)
        ran = deps.launchctl(argv)
    return Failure(AgentFailed("launchctl bootstrap", ran.output or f"exit {ran.returncode}"))


def stop(deps: Dependencies) -> Result[None, ReplicaError]:
    """Unload the agent and wait until launchd no longer lists it, so nothing reads the store while
    a restore replaces it."""
    if not agent_loaded(deps):
        return Success(None)
    ran = deps.launchctl(["bootout", _target(deps)])
    # bootout answers while Litestream still shuts down. Until its process ends it reads the store
    # and launchd lists the job, refusing a bootstrap with error 5, and a start would take the
    # dying job for a new one.
    waited = 0.0
    while agent_loaded(deps):
        if waited >= _STOP_WAIT:
            return Failure(AgentFailed("launchctl bootout", _still_listed(ran)))
        deps.sleep(_STOP_LOOK)
        waited += _STOP_LOOK
    return Success(None)


def _still_listed(bootout: Ran) -> str:
    if bootout.returncode != 0:
        return bootout.output or f"exit {bootout.returncode}"
    return f"launchd still lists the job {_STOP_WAIT:g} seconds later"


def uninstall(deps: Dependencies) -> Result[None, ReplicaError]:
    """Unload the agent and delete its plist and the config holding the keys, and keep it off
    until the next `install`. The binary stays, so a reinstall needs no download, and so does the
    name of the replica path, so a reinstall continues it."""
    hold(deps, "`backup uninstall` turned replication off")
    stopped = stop(deps)
    if isinstance(stopped, Failure):
        return stopped
    last = replicated(deps)
    if last is not None:
        _write_private(deps.runtime.last_path, last.render())
    _delete_agent_files(deps.runtime)
    return Success(None)


def forget(deps: Dependencies) -> None:
    """Erase the record of what this computer replicated, so the next start takes a new path. Called
    while the agent is stopped, before a restored store takes the old one's place. If the restore
    then breaks off, the config is gone, so launchd starts nothing on the old path at the next
    login."""
    _delete_agent_files(deps.runtime)
    deps.runtime.last_path.unlink(missing_ok=True)


def _delete_agent_files(runtime: Runtime) -> None:
    runtime.plist.unlink(missing_ok=True)
    runtime.config.unlink(missing_ok=True)


def _get(path: Path, route: str) -> Result[bytes, str]:
    """One HTTP/1.0 GET over the control socket. The server closes the connection after the
    reply, so reading to EOF collects all of it."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(path))
            client.sendall(f"GET {route} HTTP/1.0\r\nHost: litestream\r\n\r\n".encode())
            chunks: list[bytes] = []
            while chunk := client.recv(65536):
                chunks.append(chunk)
    except OSError as error:
        return Failure(f"{type(error).__name__}: {error}")
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode(errors="replace")
    if status.split(" ")[1:2] != ["200"]:
        return Failure(f"control socket answered {status!r}")
    return Success(body)


def restore(
    deps: Dependencies, path: ReplicaPath, *, output: Path, at: datetime | None
) -> Result[None, ReplicaError]:
    """Restore `path` to `output`, at `at` or the latest upload, through a config of its own that
    the agent never reads. The config holds the keys, so it lives in the runtime dir and goes
    when the restore ends."""
    found = deps.access()
    if isinstance(found, Failure):
        return Failure(found.failure())
    config = render_config(deps.settings, found.unwrap(), path=path)
    return ensure_binary(deps).bind(
        lambda binary: _run_restore(deps, binary, config=config, output=output, at=at)
    )


def _run_restore(
    deps: Dependencies, binary: Path, *, config: str, output: Path, at: datetime | None
) -> Result[None, ReplicaError]:
    with TemporaryDirectory(dir=deps.runtime.root, prefix=".restore-") as work:
        written = Path(work) / "litestream.yml"
        _write_private(written, config)
        argv = [str(binary), "restore", "-config", str(written), "-no-expand-env"]
        argv += ["-o", str(output)]
        if at is not None:
            argv += ["-timestamp", at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")]
        ran = deps.run_binary([*argv, str(deps.store)])
    if ran.returncode != 0:
        return Failure(RestoreFailed(_last_line(ran.output)))
    return Success(None)


def _last_line(output: str) -> str:
    lines = [line for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else "litestream restore failed with no output"


def connected_bucket(deps: Dependencies) -> Result[ObjectBucket, ReplicaError]:
    return (
        deps.access()
        .map(lambda access: deps.bucket(access, deps.settings.bucket))
        .alt(lambda error: error)
    )
