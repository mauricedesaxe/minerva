"""Replicate a store to S3 storage with Litestream, report on it, and restore it.

`install` sets up the launchd agent that keeps Litestream running on macOS, and `run` replicates in
the foreground on any system. `uninstall` ends the agent and deletes the key. `status` reports the
last upload. `restore` rebuilds the store from the replica, at its latest upload or at a point in
time, or from a gzip copy of a store. It verifies the copy before it writes anything. A restore into
the live store starts a new replica path, and where it restarts the agent itself, it names that path
in the bucket before it touches the store.
"""

import gzip
import shutil
import sys
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter
from returns.result import Failure, Result, Success
from sqlalchemy.exc import DatabaseError

from lazar_library import replica, replica_health
from lazar_library.object_storage import ObjectKey, describe
from lazar_library.replica_domain import Busy, NotReplicated, ReplicaError, ReplicaPath, parse_path
from lazar_library.replica_domain import describe as describe_replica
from lazar_library.store import adopt_file
from lazar_library.store_errors import StoreUnavailable
from lazar_library.store_schema import Schema, file_connection

_SIDECARS = ("-wal", "-shm")
_INTEGRITY_ROWS = TypeAdapter(list[tuple[str]])
_DANGLING_ROWS = TypeAdapter(list[tuple[str, int | None, str, int]])
"""`PRAGMA foreign_key_check`: the child table, its rowid (NULL without one), the parent, and
the foreign key's id."""


def _stdout(text: str) -> None:
    _ = sys.stdout.buffer.write(text.encode("utf-8"))
    _ = sys.stdout.buffer.flush()


def _stderr(message: str) -> None:
    _ = sys.stderr.write(f"{message}\n")


@dataclass(frozen=True)
class Dependencies:
    replication: replica.Dependencies
    schema: Schema
    """What a restored store must follow, or be upgraded to."""
    data_dir: Path
    """The store the command was asked about. Only the one `replication` names replicates."""
    out: Callable[[str], None] = field(default=_stdout)
    log: Callable[[str], None] = field(default=_stderr)

    def place(self, path: str) -> str:
        return f"{self.replication.settings.bucket}/{path}"


class RestoreRequest(BaseModel):
    """Where a restore reads from and writes to. `backup_input.BackupInput` refuses a replica time
    or path beside a gzip copy's key or file before one is built."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    at: AwareDatetime | None = None
    path: str | None = None
    key: str | None = None
    file: Path | None = None
    target: Path | None = None
    replace: bool = False


def install(deps: Dependencies) -> int:
    """Start or refresh the replication agent. Exit 0 on success, 1 on any refusal."""
    installed = _asked_about_the_replicated(deps).bind(_unless_taken).bind(replica.install)
    return _report(
        deps,
        installed.map(lambda path: f"Replicating {deps.replication.store} to {deps.place(path)}."),
    )


def uninstall(deps: Dependencies) -> int:
    """Stop the agent and delete its keys. Exit 0 on success, 1 on any refusal."""
    done = "Stopped the replication agent and deleted its config."
    if not deps.replication.launchd:
        done = "Deleted the config that held the storage key."
    stopped = _asked_about_the_replicated(deps).bind(_unless_running).bind(replica.uninstall)
    return _report(deps, stopped.map(lambda _: done))


def run(deps: Dependencies) -> int:
    """Replicate in the foreground. Returns only when it could not start."""
    ended = _asked_about_the_replicated(deps).bind(_unless_taken).bind(replica.run)
    return _report(deps, ended.map(lambda _: "Replication ended."))


type _Allowed = Result[replica.Dependencies, ReplicaError]


def _asked_about_the_replicated(deps: Dependencies) -> _Allowed:
    """One Litestream replicates one store. Pointing it at a scratch copy would stop the real
    store's replication, so a drill restores to a `target` instead."""
    if deps.data_dir.resolve() == deps.replication.settings.data_dir.resolve():
        return Success(deps.replication)
    return Failure(NotReplicated(deps.replication.store))


def _unless_running(deps: replica.Dependencies) -> _Allowed:
    return Failure(Busy(replica.FOREGROUND)) if replica.foreground_running(deps) else Success(deps)


def _unless_taken(deps: replica.Dependencies) -> _Allowed:
    other = replica.another_store(deps)
    return _unless_running(deps) if other is None else Failure(other)


def _report(deps: Dependencies, outcome: Result[str, ReplicaError]) -> int:
    if isinstance(outcome, Failure):
        deps.log(f"Error: {describe_replica(outcome.failure())}.")
        return 1
    deps.out(f"{outcome.unwrap()}\n")
    return 0


def status(deps: Dependencies) -> int:
    """Report replication, its path and its last upload. Exit 1 when unhealthy."""
    watched = deps.replication
    in_foreground = replica.foreground_running(watched)
    if not in_foreground and not replica.agent_loaded(watched):
        what = "The replication agent is not loaded" if watched.launchd else "Nothing replicates"
        deps.out(f"{what}. Run {replica_health.starter(watched)}.\n")
        return 1
    found = replica_health.health(watched)
    if isinstance(found, Failure):
        who = "Replication is running" if in_foreground else "The replication agent is loaded"
        deps.out(f"{who} but did not answer: {found.failure()}.\n")
        return 1
    return _report_health(deps, found.unwrap(), name="Replication" if in_foreground else "Agent")


def _report_health(deps: Dependencies, health: replica_health.Health, *, name: str) -> int:
    watched = deps.replication
    path = _current_path(deps)
    target = path.value_or(None)
    upload = "none yet" if health.last_upload is None else health.last_upload.isoformat()
    deps.out(
        f"{name} up for {_span(health.uptime.total_seconds())}, replicating "
        + f"{watched.store} to {deps.place(target or '(unknown)')}.\n"
        + f"Last upload: {upload}.\n"
    )
    if isinstance(path, Failure):
        deps.log(
            f"Error: reading {watched.settings.pointer} failed, because "
            + f"{describe_replica(path.failure())}."
        )
        return 1
    stall = replica_health.stalled(watched, health)
    if stall is not None:
        deps.log(f"Warning: {stall}")
        return 1
    return 0


def _current_path(deps: Dependencies) -> Result[ReplicaPath | None, ReplicaError]:
    return (
        replica.connected_bucket(deps.replication)
        .bind(lambda bucket: replica.read_pointer(bucket, deps.replication.settings))
        .map(lambda pointer: None if pointer is None else pointer.path)
    )


def _span(seconds: float) -> str:
    minutes = int(seconds // 60)
    return f"{minutes // 60}h {minutes % 60}m"


def restore(deps: Dependencies, request: RestoreRequest) -> int:
    """Verify a copy and write it. A request's `target` defaults to the store."""
    if request.path is not None:
        named = parse_path(request.path, path_prefix=deps.replication.settings.path_prefix)
        if isinstance(named, Failure):
            deps.log(f"Error: {describe_replica(named.failure())}.")
            return 1
    live = deps.replication.store
    target = request.target or deps.data_dir / deps.replication.settings.db_file
    if target.resolve() != live.resolve():
        return _restore_beside(deps, request, target=target)
    other = replica.another_store(deps.replication)
    if other is not None:
        deps.log(f"Error: {describe_replica(other)}.")
        return 1
    with replica.exclusive(deps.replication) as lock:
        if lock is None:
            busy = Busy(f"{replica.FOREGROUND} or another restore")
            deps.log(f"Error: {describe_replica(busy)}.")
            return 1
        return _restore_live(deps, request, target=live)


def _restore_beside(deps: Dependencies, request: RestoreRequest, *, target: Path) -> int:
    stamp = _stamp(deps)
    if _blocked(deps, target, stamp=stamp, replace=request.replace):
        return 1
    with _work_dir(target) as work:
        made = _make_copy(deps, request, work=Path(work))
        if isinstance(made, Failure):
            deps.log(f"Error: {made.failure()}")
            return 1
        if _blocked(deps, target, stamp=stamp, replace=request.replace):
            return 1
        _swap(deps, made.unwrap(), target=target, stamp=stamp)
    return 0


def _restore_live(deps: Dependencies, request: RestoreRequest, *, target: Path) -> int:
    """Replace the store that replicates. Its agent stops first. Then the bucket names a new path,
    while a refusal can still leave the old store in place. The record of the old path goes before
    the swap, so however this ends, the restored store can only start a new path."""
    stamp = _stamp(deps)
    if _blocked(deps, target, stamp=stamp, replace=request.replace):
        return 1
    with _work_dir(target) as work:
        made = _make_copy(deps, request, work=Path(work))
        if isinstance(made, Failure):
            deps.log(f"Error: {made.failure()}")
            return 1
        if not _stopped(deps):
            return 1
        _checkpoint(deps, target)
        if _blocked(deps, target, stamp=stamp, replace=request.replace):
            return _resume(deps)
        prepared = _prepare_restart(deps)
        if isinstance(prepared, Failure):
            deps.log(
                "Error: a new replica path could not be prepared, because "
                + f"{describe_replica(prepared.failure())}. The store is unchanged."
            )
            return _resume(deps)
        replica.forget(deps.replication)
        _swap(deps, made.unwrap(), target=target, stamp=stamp)
    return _replicate_anew(deps, prepared.unwrap())


def _work_dir(target: Path) -> TemporaryDirectory[str]:
    """Beside the target, so the last step of a restore is one atomic rename."""
    target.parent.mkdir(parents=True, exist_ok=True)
    return TemporaryDirectory(dir=target.parent, prefix=".lazar-library-restore-")


@dataclass(frozen=True)
class _Copy:
    """A verified store, and where it came from."""

    file: Path
    origin: str


def _swap(deps: Dependencies, made: _Copy, *, target: Path, stamp: str) -> None:
    for path, aside in _asides(target, stamp=stamp):
        _ = path.replace(aside)
        deps.log(f"Moved {path} to {aside}.")
    _ = made.file.replace(target)
    deps.out(f"Restored {made.origin} to {target}.\n")


def _stopped(deps: Dependencies) -> bool:
    """Hold replication off, then stop the agent. The hold keeps a concurrent command's
    `check_after_write` from restarting it on the old path while the file is swapped. Only the
    start that follows the swap lifts it."""
    replica.hold(deps.replication, "a restore is replacing the store")
    stopped = replica.stop(deps.replication)
    if isinstance(stopped, Failure):
        deps.log(
            f"Error: {describe_replica(stopped.failure())}. The store is unchanged. "
            + "Run `backup install` to lift the hold."
        )
        return False
    return True


def _resume(deps: Dependencies) -> int:
    """The store was not touched, so replication continues. `install` also mends a pointer whose
    write took effect although its reply was lost. If the storage does not answer it, the agent
    goes back to the path it had."""
    if not deps.replication.launchd:
        deps.replication.runtime.hold.unlink(missing_ok=True)
        return 1
    resumed = replica.install(deps.replication)
    if isinstance(resumed, Success):
        return 1
    why = describe_replica(resumed.failure())
    if isinstance(replica.reload(deps.replication), Failure):
        deps.log(f"Error: replication did not resume, because {why}. Run `backup install`.")
        return 1
    deps.log(
        "Warning: replication resumed on the path it had, but the bucket could not be checked, "
        + f"because {why}. Run `backup install` once that is fixed."
    )
    return 1


def _prepare_restart(deps: Dependencies) -> Result[replica.Prepared | None, ReplicaError]:
    """None where `backup run` starts replication and names the new path, so there a restore from a
    local file needs no storage."""
    if not deps.replication.launchd:
        return Success(None)
    return replica.prepare(deps.replication, anew=True)


def _replicate_anew(deps: Dependencies, prepared: replica.Prepared | None) -> int:
    """Start on the new path, or say how to where a service manager does the starting."""
    if prepared is None:
        deps.replication.runtime.hold.unlink(missing_ok=True)
        deps.out("Start `backup run` to replicate it to a new path.\n")
        return 0
    started = replica.start(deps.replication, prepared)
    if isinstance(started, Failure):
        deps.log(
            "Error: the store is restored, but replication did not restart, because "
            + f"{describe_replica(started.failure())}. Run `backup install`."
        )
        return 1
    deps.out(f"Replicating to the new path {deps.place(started.unwrap())}.\n")
    return 0


def _make_copy(deps: Dependencies, request: RestoreRequest, *, work: Path) -> Result[_Copy, str]:
    """Write a verified copy into `work` and name where it came from."""
    restored = work / deps.replication.settings.db_file
    if request.key is None and request.file is None:
        path = _replica_path(deps, request.path)
        if isinstance(path, Failure):
            return path
        made = _from_replica(deps, path.unwrap(), at=request.at, restored=restored)
    else:
        made = _from_gzip(deps, request, work=work, restored=restored)
    return made.map(lambda origin: _Copy(restored, origin))


def _replica_path(deps: Dependencies, named: str | None) -> Result[ReplicaPath, str]:
    settings = deps.replication.settings
    if named is not None:
        return parse_path(named, path_prefix=settings.path_prefix).alt(
            lambda error: f"{describe_replica(error)}."
        )
    found = replica.connected_bucket(deps.replication).bind(
        lambda bucket: replica.read_pointer(bucket, settings)
    )
    if isinstance(found, Failure):
        return Failure(f"{describe_replica(found.failure())}.")
    current = found.unwrap()
    if current is None:
        return Failure(f"{settings.pointer} is missing, so there is no replica to restore.")
    if current.store != str(settings.store):
        return Failure(
            f"{settings.pointer} names {current.path} for {current.store}, not "
            + f"{settings.store}. Pass its `path` to restore it anyway."
        )
    return Success(current.path)


def _from_replica(
    deps: Dependencies, path: ReplicaPath, *, at: datetime | None, restored: Path
) -> Result[str, str]:
    origin = deps.place(path) + ("" if at is None else f" as of {at.isoformat()}")
    restored_copy = replica.restore(deps.replication, path, output=restored, at=at)
    if isinstance(restored_copy, Failure):
        return Failure(f"{describe_replica(restored_copy.failure())}.")
    return _verified(deps, restored, origin=origin)


def _from_gzip(
    deps: Dependencies, request: RestoreRequest, *, work: Path, restored: Path
) -> Result[str, str]:
    origin = str(request.file) if request.file is not None else str(request.key)
    fetched = _fetch(deps, request, work=work)
    if isinstance(fetched, Failure):
        return fetched
    try:
        with gzip.open(fetched.unwrap(), "rb") as source, restored.open("wb") as target:
            shutil.copyfileobj(source, target)
    except (gzip.BadGzipFile, EOFError, zlib.error) as error:
        return Failure(f"refusing {origin}: not a gzip file: {error}")
    return _verified(deps, restored, origin=origin)


def _fetch(deps: Dependencies, request: RestoreRequest, *, work: Path) -> Result[Path, str]:
    if request.file is not None:
        if request.file.is_file():
            return Success(request.file)
        return Failure(f"no file at {request.file}.")
    downloaded = work / "download.sqlite3.gz"
    bucket = replica.connected_bucket(deps.replication)
    if isinstance(bucket, Failure):
        return Failure(f"{describe_replica(bucket.failure())}.")
    fetched = bucket.unwrap().get_file(ObjectKey(str(request.key)), downloaded)
    if isinstance(fetched, Failure):
        return Failure(f"{describe(fetched.failure())}.")
    return Success(downloaded)


def _checkpoint(deps: Dependencies, target: Path) -> None:
    """Fold the WAL into the file before it is moved aside, so the safety copy holds every
    committed transaction even if its sidecars are lost. The agent has stopped, so nothing else
    holds the store; the sidecars still move with it, so a failure here costs nothing."""
    if not target.exists():
        return
    try:
        _ = _pragma(target, "wal_checkpoint(TRUNCATE)")
    except DatabaseError as error:
        deps.log(f"Warning: could not checkpoint {target}: {error.orig}. Its WAL moves with it.")


def _stamp(deps: Dependencies) -> str:
    return f"{deps.replication.now().astimezone(UTC):%Y%m%dT%H%M%SZ}"


def _asides(target: Path, *, stamp: str) -> list[tuple[Path, Path]]:
    """What stands at the target, each with its aside name: the store, its SQLite sidecars, and the
    dir Litestream keeps beside it, which describes the replaced file and must not survive into the
    restored one. Listed again once the agent stopped, because its clean close can remove the
    sidecars.

    SQLite finds a database's WAL by appending `-wal` to the database's own name, so a sidecar's
    aside name is the store's aside name plus the suffix."""
    ending = f".before-restore-{stamp}"
    state = replica.local_state(target)
    named = [
        (target, target.with_name(target.name + ending)),
        *(
            (
                target.with_name(target.name + suffix),
                target.with_name(target.name + ending + suffix),
            )
            for suffix in _SIDECARS
        ),
        (state, state.with_name(state.name + ending)),
    ]
    return [(path, aside) for path, aside in named if path.exists()]


def _blocked(deps: Dependencies, target: Path, *, stamp: str, replace: bool) -> bool:
    """Never overwrite silently: an existing target needs `--replace`, and an aside name stays."""
    if target.is_dir():
        deps.log(f"Error: {target} is a folder. Name the file to restore to.")
        return True
    existing = _asides(target, stamp=stamp)
    if existing and not replace:
        deps.log(f"Error: {existing[0][0]} exists. Pass --replace to move it aside first.")
        return True
    taken = [aside for _, aside in existing if aside.exists()]
    if taken:
        deps.log(f"Error: {taken[0]} exists. Run restore again.")
        return True
    return False


def _verified(deps: Dependencies, restored: Path, *, origin: str) -> Result[str, str]:
    """Prove the copy before anything is moved: integrity, a version state the host wrote, an
    upgrade to the head with the head's fingerprint, and no dangling foreign keys."""
    return (
        _check_integrity(restored)
        .bind(lambda _: _upgrade(restored, deps.schema))
        .map(lambda _: origin)
        .alt(lambda why: f"refusing {origin}: {why}")
    )


def _pragma(path: Path, statement: str) -> list[tuple[object, ...]]:
    """Run one PRAGMA against a store file and return its rows. The live store qualifies only once
    its agent has stopped."""
    with file_connection(path) as connection:
        return [tuple(row) for row in connection.exec_driver_sql(f"PRAGMA {statement}")]


def _check_integrity(restored: Path) -> Result[None, str]:
    try:
        rows = _INTEGRITY_ROWS.validate_python(_pragma(restored, "integrity_check"))
    except DatabaseError as error:
        return Failure(f"not a SQLite database: {error.orig}")
    if rows != [("ok",)]:
        return Failure("integrity_check failed: " + "; ".join(row[0] for row in rows))
    return Success(None)


def _upgrade(restored: Path, schema: Schema) -> Result[None, str]:
    try:
        adopt_file(restored, schema)
        dangling = _DANGLING_ROWS.validate_python(_pragma(restored, "foreign_key_check"))
    except StoreUnavailable as error:
        return Failure(str(error))
    except DatabaseError as error:
        return Failure(f"the upgrade to the head failed: {error.orig}")
    if dangling:
        first = dangling[0]
        return Failure(
            f"foreign_key_check found {len(dangling)} dangling rows, first {first[0]} rowid "
            + f"{first[1]} pointing at a missing {first[2]} row"
        )
    return Success(None)
