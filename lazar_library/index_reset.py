"""Empty the index of records and fill it again, as after a restore, and notice a namespace that
is gone. Which workspace namespaces may hold record rows is read from the store and from
TurboPuffer's own list, so an index that ran ahead of a restored store is emptied too. Which resets
are unfinished, `index_resets` says, not the notes: a workspace can keep rows of notes the store no
longer has, and a note's mark goes when it moves or its namespace is found gone."""

from collections.abc import Collection as Group
from dataclasses import dataclass

from returns.result import Failure, Result, Success
from sqlalchemy import case, delete, insert, select, update
from sqlalchemy.orm import Session
from turbopuffer import NotFoundError, TurbopufferError

from lazar_library.gemini import ProviderFailure
from lazar_library.namespace import ContentNamespace
from lazar_library.store import write
from lazar_library.store_records_models import INDEX_RESETS, Record
from lazar_library.vectors import SearchIndex


@dataclass(frozen=True)
class Reset:
    """A reset some run asked for and none has finished: of these workspaces, or of all."""

    workspaces: frozenset[str] | None


def start_reset(session: Session, *, workspaces: Group[str] | None = None) -> None:
    """Ask for the index to be emptied of records and filled again from the vectors the store
    keeps, in `workspaces` or in all. The ask is durable, so whichever run of those workspaces
    comes next finishes a reset that broke off, even of a workspace no note is in."""
    asked: tuple[str | None, ...] = (None,) if workspaces is None else tuple(sorted(workspaces))
    with write(session):
        held = set(session.scalars(select(INDEX_RESETS.c.workspace)))
        for workspace in asked:
            if workspace not in held:
                _ = session.execute(insert(INDEX_RESETS).values(workspace=workspace))


def held_workspaces(session: Session) -> list[str]:
    """Every workspace whose namespace may hold record rows: one a record is in, or one that still
    holds rows of a record that left it."""
    named = set(session.scalars(select(Record.workspace).distinct()))
    named.update(_indexed_workspaces(session))
    return sorted(named)


def _indexed_workspaces(session: Session) -> set[str]:
    held = select(Record.indexed_workspace).where(Record.indexed_workspace.is_not(None))
    return {name for name in session.scalars(held.distinct()) if name is not None}


def forget_missing(session: Session, target: SearchIndex) -> None:
    """Send again every record whose namespace is gone, as when it was deleted by hand."""
    for workspace in sorted(_indexed_workspaces(session)):
        if not namespace_is_missing(target.namespaces.child("workspace", workspace)):
            continue
        with write(session):
            _ = session.execute(
                update(Record)
                .where(Record.indexed_workspace == workspace)
                .values(indexed_version=0, indexed_workspace=None)
            )


def namespace_is_missing(namespace: ContentNamespace) -> bool:
    """Any other failure is left to the run's own writes, which report it."""
    try:
        _ = namespace.multi_query(
            queries=[{"rank_by": ("id", "asc"), "top_k": 1, "filters": ("id", "Gt", "")}]
        )
    except NotFoundError:
        return True
    except TurbopufferError:
        return False
    return False


def unfinished_reset(session: Session, *, workspaces: Group[str] | None = None) -> Reset | None:
    """The reset a run of `workspaces`, or of all, has to finish first: of every workspace it
    reaches when a reset of all is unfinished, and otherwise of the asked workspaces it reaches.
    A workspace the run reaches but no reset asked for is left as it is."""
    asked = set(session.scalars(select(INDEX_RESETS.c.workspace)))
    named = frozenset(name for name in asked if name is not None)
    if workspaces is not None:
        reached = frozenset(workspaces) if None in asked else named & frozenset(workspaces)
        return Reset(reached) if reached else None
    if not asked:
        return None
    return Reset(None) if None in asked else Reset(named)


def finish_reset(
    session: Session,
    target: SearchIndex,
    *,
    searchable: Group[str],
    workspaces: Group[str] | None = None,
) -> Result[None, ProviderFailure]:
    """The asks go last: until the index is known to be empty of records, it can hold ones this
    store never had, which no later step would remove. Without `workspaces`, every namespace a
    record is in or left rows in is emptied of records, and so is every other workspace's namespace
    of this library. With them, only theirs. Every live record of those workspaces waits to be sent
    again from before the first delete, current or not, since its rows go; only those asks go."""
    if workspaces is None:
        try:
            listed = target.namespaces.children("workspace")
        except TurbopufferError as error:
            return Failure(ProviderFailure(f"TurboPuffer listing failed: {error}", retryable=True))
        emptied = {*held_workspaces(session), *listed}
    else:
        emptied = set(workspaces)
    cleared = update(Record).where(
        Record.collection.in_(sorted(searchable)), Record.deleted_at.is_(None)
    )
    if workspaces is not None:
        cleared = cleared.where(Record.workspace.in_(sorted(workspaces)))
    # Before the first delete: one that succeeds before a later one fails takes rows away, and
    # until the notes count as waiting, nothing sends them again or searches them in the store.
    with write(session):
        _ = session.execute(cleared.values(indexed_version=0))
    for workspace in sorted(emptied):
        try:
            _ = target.namespaces.child("workspace", workspace).write(
                delete_by_filter=("collection", "In", sorted(searchable))
            )
        except NotFoundError:
            pass
        except TurbopufferError as error:
            return Failure(ProviderFailure(f"TurboPuffer delete failed: {error}", retryable=True))
    # A moved record's rows can sit in a namespace this reset did not empty: it keeps naming that
    # one, so the next send removes them there.
    kept = case(
        (Record.indexed_workspace.in_(sorted(emptied)), None), else_=Record.indexed_workspace
    )
    done = delete(INDEX_RESETS)
    if workspaces is not None:
        done = done.where(INDEX_RESETS.c.workspace.in_(sorted(workspaces)))
    with write(session):
        _ = session.execute(cleared.values(indexed_workspace=kept))
        _ = session.execute(done)
    return Success(None)


def named_resets(session: Session) -> list[str]:
    """The workspaces unfinished resets name one by one, leaving out a reset of all."""
    named = select(INDEX_RESETS.c.workspace).where(INDEX_RESETS.c.workspace.is_not(None))
    return [name for name in session.scalars(named) if name is not None]
