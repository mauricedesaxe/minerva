"""Where a restore into the live store puts what it replaces: the aside names, and the refusal to
overwrite one that stands."""

from collections.abc import Callable
from pathlib import Path

from sqlalchemy.exc import DatabaseError

from lazar_library import replica
from lazar_library.backup_verify import pragma

_SIDECARS = ("-wal", "-shm")


def checkpoint(log: Callable[[str], None], target: Path) -> None:
    """Fold the WAL into the file before it is moved aside, so the safety copy holds every
    committed transaction even if its sidecars are lost. The agent has stopped, so nothing else
    holds the store; the sidecars still move with it, so a failure here costs nothing."""
    if not target.exists():
        return
    try:
        _ = pragma(target, "wal_checkpoint(TRUNCATE)")
    except DatabaseError as error:
        log(f"Warning: could not checkpoint {target}: {error.orig}. Its WAL moves with it.")


def asides(target: Path, *, stamp: str) -> list[tuple[Path, Path]]:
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


def blocked(log: Callable[[str], None], target: Path, *, stamp: str, replace: bool) -> bool:
    """Never overwrite silently: an existing target needs `--replace`, and an aside name stays."""
    if target.is_dir():
        log(f"Error: {target} is a folder. Name the file to restore to.")
        return True
    existing = asides(target, stamp=stamp)
    if existing and not replace:
        log(f"Error: {existing[0][0]} exists. Pass --replace to move it aside first.")
        return True
    taken = [aside for _, aside in existing if aside.exists()]
    if taken:
        log(f"Error: {taken[0]} exists. Run restore again.")
        return True
    return False
