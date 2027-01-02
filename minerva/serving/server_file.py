"""The server's own file, beside the store: who may call, what was spent today, when each Git
clone was last fetched, OAuth state, sealed connector credentials, and the ingestion job queue.

It is never part of the store. A backup or portable export of the notes leaves it out, so
restoring old notes cannot bring back a removed token or leak sealed connector credentials. A lost
file costs new tokens, reconnected external sources, and pending ingestion job state, no notes.
"""

import fcntl
import os
import sqlite3
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from minerva.store_errors import StoreUnavailable

_TABLES = """
CREATE TABLE callers (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    token_sha256 TEXT UNIQUE,
    added_at TEXT NOT NULL,
    removed_at TEXT
);
CREATE TABLE spending (day TEXT PRIMARY KEY, nano_usd INTEGER NOT NULL);
CREATE TABLE fetches (project TEXT PRIMARY KEY, fetched_at TEXT, failed_at TEXT);
"""


@dataclass(frozen=True)
class ServerFile:
    path: Path

    @contextmanager
    def read(self) -> Generator[sqlite3.Connection | None]:
        """None when there is no file, which means that nobody may call and nothing was spent."""
        if not self.path.parent.is_dir():
            raise StoreUnavailable(
                f"no data dir at {self.path.parent}. Create it, or correct the path"
            )
        if not self.path.is_file():
            yield None
            return
        with self._connection() as connection:
            yield connection

    @contextmanager
    def write(self) -> Generator[sqlite3.Connection]:
        """One transaction that holds the file's write lock."""
        if not self.path.exists():
            self._create()
        with self._connection() as connection:
            _ = connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except BaseException:
                _ = connection.execute("ROLLBACK")
                raise
            _ = connection.execute("COMMIT")

    def _create(self) -> None:
        """Made under another name and moved into place whole, so nobody opens it half made. The
        lock is on the folder, for the first writers to take turns."""
        new = self.path.with_name(f"{self.path.name}.new")
        try:
            with _folder_locked(self.path.parent):
                if self.path.exists():
                    return
                # SQLite would play the log of a lost file into this one, removed tokens included.
                for left in (new, *(Path(f"{self.path}{end}") for end in ("-wal", "-shm"))):
                    left.unlink(missing_ok=True)
                # Only its owner may read it.
                os.close(os.open(new, os.O_CREAT | os.O_EXCL, 0o600))
                with closing(sqlite3.connect(new)) as connection:
                    # Kept in the file from here on. It lets a token be checked during a write.
                    _ = connection.execute("PRAGMA journal_mode = WAL")
                    _ = connection.executescript(_TABLES)
                _ = new.rename(self.path)
        except (OSError, sqlite3.DatabaseError) as error:
            raise StoreUnavailable(
                f"the server's file {self.path} cannot be made ({error})"
            ) from error

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection]:
        """`mode=rw`, so a file deleted in between is an error and never a new, empty one."""
        try:
            with closing(
                sqlite3.connect(f"{self.path.absolute().as_uri()}?mode=rw", uri=True, timeout=5)
            ) as connection:
                connection.isolation_level = None
                yield connection
        except sqlite3.DatabaseError as error:
            raise StoreUnavailable(
                f"the server's file {self.path.name} cannot be used ({error}). If it is damaged, "
                + "delete it and give everyone a new token"
            ) from error


def beside(data_dir: Path, db_file: str) -> ServerFile:
    return ServerFile(data_dir / f"{Path(db_file).stem}.server.sqlite3")


@contextmanager
def _folder_locked(folder: Path) -> Generator[None]:
    opened = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(opened, fcntl.LOCK_EX)
        yield
    finally:
        os.close(opened)
