"""The one line that every save through the server waits in."""

import asyncio
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

_BUSY_SECONDS = 1.0
_ASIDE_SECONDS = 0.15
"""Longer than the 0.1 seconds after which SQLite asks again for a write lock it did not get."""


class SaveQueue:
    """One thread, so saves run in the order they came and never fight each other for SQLite's
    write lock.

    Another process, such as the command, waits for that lock by asking now and then, and gives up
    after five seconds. Saves that follow each other at once leave it no moment to get in, which
    on a slow disk it never does. So a queue that stays busy steps aside every second."""

    def __init__(self) -> None:
        self._thread: ThreadPoolExecutor = ThreadPoolExecutor(
            1, thread_name_prefix="lazar-library-saves"
        )
        self._busy_since: float = 0.0
        self._ended: float = 0.0

    async def run[T](self, save: Callable[[], T]) -> T:
        def in_turn() -> T:
            self._step_aside()
            try:
                return save()
            finally:
                self._ended = time.monotonic()

        return await asyncio.get_running_loop().run_in_executor(self._thread, in_turn)

    def _step_aside(self) -> None:
        now = time.monotonic()
        if now - self._ended >= _ASIDE_SECONDS:
            self._busy_since = now
        elif now - self._busy_since >= _BUSY_SECONDS:
            time.sleep(_ASIDE_SECONDS)
            self._busy_since = time.monotonic()
