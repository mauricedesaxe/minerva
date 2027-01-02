"""What the server does between calls: fetch the Git clones, and index what changed for search by
meaning, inside the day's spending limit."""

import logging
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, ConfigDict
from returns.result import Failure
from sqlalchemy.orm import Session

from minerva.chunks import stored_counts
from minerva.environment import read_ingest_settings
from minerva.ingest_route_a import process_route_a_jobs
from minerva.library import Library
from minerva.runs import IndexRun, held_alone, index_all, index_lock, pending_count
from minerva.serving.clones import Clones
from minerva.serving.server_file import beside
from minerva.serving.spending import (
    DailyBudget,
    DailyLimitReached,
    PaidPost,
    ServerStopping,
)
from minerva.vectors import SearchIndex

_LOG = logging.getLogger(__name__)
SECONDS_BETWEEN_RUNS = 300
"""How soon a run that failed, or that found another one working, is tried again."""
_SETTLE_SECONDS = 2.0
"""Lets a burst of saves end, so that one run takes them all."""
_KEPT_FOR_SEARCHES = Decimal("0.1")
"""The share of the day's limit that indexing leaves alone, so searches still work beside it."""


class LastRun(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    finished_at: str
    embedded: int
    upserted: int
    cost_usd: str
    stopped: str | None


@dataclass(frozen=True)
class Indexing:
    target: SearchIndex
    budget: DailyBudget


class Background:
    """One thread. It wakes after a save, when a fetch is due, and every few minutes."""

    def __init__(
        self,
        library: Library,
        data_dir: Path,
        *,
        clones: Clones,
        indexing: Indexing | None,
        fetch_seconds: int,
        budget: DailyBudget | None = None,
        settle_seconds: float = _SETTLE_SECONDS,
    ) -> None:
        self._library: Library = library
        self._data_dir: Path = data_dir
        self._clones: Clones = clones
        self._indexing: Indexing | None = indexing
        self._budget: DailyBudget | None = (
            budget if budget is not None else (None if indexing is None else indexing.budget)
        )
        self._fetch_seconds: int = fetch_seconds
        self._settle_seconds: float = settle_seconds
        self._next_fetch: float = 0.0
        self.woken: threading.Event = threading.Event()
        """Set after a save or a delete, so the index follows it soon."""
        self._stopping: threading.Event = threading.Event()
        self.last_run: LastRun | None = None

    @contextmanager
    def running(self) -> Generator[None]:
        """A daemon thread, because a run may wait minutes for a provider. One cut off by the end
        of the process leaves its items pending, and the one request it waited for counted."""
        self._stopping.clear()
        thread = threading.Thread(target=self._loop, name="minerva-background", daemon=True)
        thread.start()
        try:
            yield
        finally:
            self._stopping.set()
            self.woken.set()
            thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                self.work()
            except ServerStopping:
                return
            except Exception:  # noqa: BLE001  # A bug in one run must not end every later one.
                _LOG.exception("The background work failed. It is tried again in a few minutes.")
            _ = self.woken.wait(self._pause())
            _ = self._stopping.wait(self._settle_seconds)
            self.woken.clear()

    def _pause(self) -> float:
        if self._fetch_seconds == 0:
            return SECONDS_BETWEEN_RUNS
        return min(max(self._next_fetch - time.monotonic(), 0.0), SECONDS_BETWEEN_RUNS)

    def work(self) -> None:
        if self._fetch_seconds and time.monotonic() >= self._next_fetch:
            self._next_fetch = time.monotonic() + self._fetch_seconds
            # Two servers of one store, as when several agents each start their own over stdio,
            # would run into each other's Git locks.
            lock = f"{Path(self._library.db_file).stem}.server.fetch.lock"
            with held_alone(self._data_dir / lock) as held:
                if held:
                    for name, reason in self._clones.fetch().items():
                        _LOG.warning("Fetching %s failed: %s", name, reason)
        if self._indexing is not None:
            self._index(self._indexing)
        self._enrich_route_a()

    def _enrich_route_a(self) -> None:
        if self._budget is None or self._stopping.is_set():
            return
        parsed = read_ingest_settings()
        if isinstance(parsed, Failure):
            _LOG.warning("Route A ingestion skipped due to invalid settings: %s", parsed.failure())
            return
        ingest = parsed.unwrap()
        if not ingest.effective_api_key:
            return
        up_to = self._budget.limit * (1 - _KEPT_FOR_SEARCHES)
        lock = f"{Path(self._library.db_file).stem}.server.ingest.lock"
        with held_alone(self._data_dir / lock) as held:
            if not held:
                return
            _ = process_route_a_jobs(
                self._library,
                self._data_dir,
                server_file=beside(self._data_dir, self._library.db_file),
                budget=self._budget,
                settings=ingest,
                up_to=up_to,
                stopping=self._stopping,
            )

    def _index(self, indexing: Indexing) -> None:
        """With the limit used up it still runs, because removing a note from the index and
        sending a changed status cost nothing at Gemini."""
        with (
            index_lock(self._data_dir, self._library.db_file) as held,
            self._library.session(self._data_dir) as session,
        ):
            if not held:
                return
            run = self._run(session, indexing)
        if run.stopped is not None:
            _LOG.warning("Indexing stopped with %d notes waiting: %s", run.pending, run.stopped)
        self.last_run = LastRun(
            finished_at=datetime.now(UTC).isoformat(),
            embedded=run.embedded,
            upserted=run.upserted,
            cost_usd=f"{run.cost:f}",
            stopped=run.stopped,
        )

    def _run(self, session: Session, indexing: Indexing) -> IndexRun:
        budget = indexing.budget
        up_to = budget.limit * (1 - _KEPT_FOR_SEARCHES)
        client = indexing.target.client
        post = PaidPost(
            client.post,
            budget,
            up_to=up_to,
            stopping=self._stopping,
            counted=stored_counts(session, indexing.target.model),
        )
        run = IndexRun()
        try:
            return index_all(
                session,
                replace(indexing.target, client=replace(client, post=post)),
                library=self._library,
                max_usd=max(up_to - budget.spent(), Decimal(0)),
                run=run,
            )
        except DailyLimitReached:
            run.pending = pending_count(session, self._library)
            run.stopped = "Indexing has used up what this server may spend on it today (UTC)."
            return run
