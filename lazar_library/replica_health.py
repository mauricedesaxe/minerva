"""Watch replication: read its health, warn on stalled uploads, restart the agent after writes.

Litestream answers on its control socket, which `Dependencies.query` reads. A host passes
`check_after_write` to its store as `after_write`, so it warns about a stopped or stalled replica.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ValidationError
from returns.result import Failure, Result, Success

from lazar_library.replica import (
    Dependencies,
    agent_loaded,
    another_store,
    foreground_running,
    install,
    load_agent,
)
from lazar_library.replica_domain import describe

UPLOAD_LIMIT = timedelta(minutes=5)
"""How long Litestream may go without a successful upload before it counts as stalled. It uploads
its first snapshot before it reports one, so five minutes leaves room for a large store or a slow
link."""


_STOPPED = "Warning: the store is not replicating, because"


class _DatabaseState(BaseModel):
    path: str
    status: str
    last_sync_at: AwareDatetime | None = None


class _Listing(BaseModel):
    databases: list[_DatabaseState]


class _SyncState(BaseModel):
    path: str
    error: str = ""


class _SyncStates(BaseModel):
    databases: list[_SyncState]


class _Info(BaseModel):
    uptime_seconds: int


@dataclass(frozen=True)
class Health:
    """What the running Litestream reports. `last_upload` is its last successful upload, and is
    None until the first one lands. Litestream also moves it on when it has nothing new to upload,
    so it stays fresh while Litestream cannot read the store. `sync_error` tells that case apart:
    it is why the last read of the store failed."""

    uptime: timedelta
    last_upload: datetime | None
    sync_error: str | None


def health(deps: Dependencies) -> Result[Health, str]:
    ask = partial(deps.query, deps.runtime.socket)
    return Result.do(
        found
        for info in ask("/info").bind(_parse(_Info))
        for listing in ask("/list").bind(_parse(_Listing))
        for states in ask("/debug/sync-status").bind(_parse(_SyncStates))
        for found in _health(deps, info=info, listing=listing, states=states)
    )


def _health(
    deps: Dependencies, *, info: _Info, listing: _Listing, states: _SyncStates
) -> Result[Health, str]:
    errors = [state.error for state in states.databases if Path(state.path) == deps.store]
    for listed in listing.databases:
        if Path(listed.path) == deps.store:
            uptime = timedelta(seconds=info.uptime_seconds)
            return Success(Health(uptime, listed.last_sync_at, "".join(errors) or None))
    return Failure(f"it does not replicate {deps.store}")


def _parse[M: BaseModel](model: type[M]) -> Callable[[bytes], Result[M, str]]:
    def parse(body: bytes) -> Result[M, str]:
        try:
            return Success(model.model_validate_json(body))
        except ValidationError as error:
            return Failure(f"unexpected control socket reply: {error.error_count()} errors")

    return parse


def check_after_write(data_dir: Path, deps: Dependencies) -> None:
    """Keep the live store replicating, called when a command that wrote exits.

    A scratch store never replicates. A missing agent is installed or loaded, unless a hold
    keeps it off, which is then reported. Replication that cannot copy new saves, or has not
    uploaded for `UPLOAD_LIMIT`, gets a warning."""
    if data_dir.resolve() != deps.settings.data_dir.resolve():
        return
    if not agent_loaded(deps):
        if deps.runtime.hold.is_file():
            reason = deps.runtime.hold.read_text().strip()
            deps.log(f"{_STOPPED} {reason}. Run {starter(deps)}.")
            return
        if not foreground_running(deps):
            _start(deps)
            return
    found = health(deps)
    see = f"See {deps.runtime.log}, or run" if deps.launchd else "Run"
    if isinstance(found, Failure):
        deps.log(
            f"Warning: replication is running but did not answer ({found.failure()}). "
            + f"{see} `backup status`."
        )
        return
    stall = stalled(deps, found.unwrap())
    if stall is not None:
        deps.log(f"Warning: {stall} {see} {starter(deps)}.")


def starter(deps: Dependencies) -> str:
    """The command that starts replication on this system."""
    return "`backup install`" if deps.launchd else "`backup run`"


def stalled(deps: Dependencies, state: Health) -> str | None:
    """Why new saves are not reaching the bucket, or None when they are or Litestream only just
    started."""
    if state.sync_error is not None:
        return f"Litestream cannot copy new saves ({state.sync_error})."
    if state.last_upload is None:
        if state.uptime < UPLOAD_LIMIT:
            return None
        return f"replication has uploaded nothing in the {_minutes(state.uptime)} it has run."
    age = deps.now() - state.last_upload
    if age < UPLOAD_LIMIT:
        return None
    return f"replication last uploaded {_minutes(age)} ago."


def _minutes(span: timedelta) -> str:
    return f"{int(span.total_seconds() // 60)} minutes"


def _start(deps: Dependencies) -> None:
    if not deps.launchd:
        deps.log(f"{_STOPPED} `backup run` is not running.")
        return
    other = another_store(deps)
    if other is not None:
        deps.log(f"{_STOPPED} {describe(other)}.")
        return
    if deps.runtime.plist.is_file():
        loaded = load_agent(deps)
        message = "Started the replication agent."
    else:
        loaded = install(deps).map(lambda _: None)
        message = "Installed and started the replication agent."
    if isinstance(loaded, Failure):
        deps.log(f"{_STOPPED} {describe(loaded.failure())}.")
        return
    deps.log(message)
