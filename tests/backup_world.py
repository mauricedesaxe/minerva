"""A backup's surroundings for the tests: a bucket in memory, launchd for one agent, a release
archive built on the fly, and a `World` that wires them into the real dependencies."""

import gzip
import hashlib
import io
import json
import sqlite3
import stat
import tarfile
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from returns.result import Failure, Result, Success

from lazar_library import backup, replica
from lazar_library.backup_cli import Answer, run_backup
from lazar_library.backup_input import BackupInput
from lazar_library.object_storage import (
    Bucket,
    ObjectBucket,
    ObjectKey,
    ObjectMissing,
    StorageAccess,
    StorageError,
)
from lazar_library.replica_domain import Archive, Ran, ReplicaSettings, Runtime
from lazar_library.store import DB_FILE, write
from tests.host import READER, insert, open_reader

NOW = datetime(2026, 10, 21, 8, tzinfo=UTC)
SIGNING_KEY = "s3cr$t-not-a-real-key"
ACCESS = StorageAccess("auto", "access-id", SIGNING_KEY, "https://s3.example.test")
BINARY_BYTES = b"#!/bin/sh\necho litestream\n"
BUCKET = Bucket("teahouse-backups")
POINTER = ObjectKey("replica/CURRENT")
PREFIX = "replica/teahouse-"
FIRST_PATH = f"{PREFIX}20261021T080000Z"
UNREADABLE = (
    "sync: open temp ltx file: open /tea/.library.sqlite3-litestream/ltx/0/"
    + "0000000000000002-0000000000000002.ltx.tmp: permission denied"
)
"""What Litestream 0.5.17 reports when it may not write its own folder beside the store."""
SAVED = Path(__file__).parent / "fixtures/background_job"
"""Written by the program the backup was moved from, for made-up names."""


class FakeBucket:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail: StorageError | None = None
        self.refuse: dict[str, StorageError] = {}
        """Fails one kind of operation, as a key that may read but not write does."""
        self.before: Callable[[str], None] = lambda _operation: None
        """Called ahead of each operation, so a test can break off there."""

    def operations(self, _access: StorageAccess, name: Bucket) -> ObjectBucket:
        assert name == BUCKET
        return ObjectBucket(put_file=self._put, get_file=self._get, delete=self._delete)

    def _put(self, key: ObjectKey, path: Path, _content_type: str) -> Result[None, StorageError]:
        self.before("put")
        refused = self.fail or self.refuse.get("put")
        if refused is not None:
            return Failure(refused)
        self.objects[key] = path.read_bytes()
        return Success(None)

    def _get(self, key: ObjectKey, path: Path) -> Result[None, StorageError]:
        self.before("get")
        refused = self.fail or self.refuse.get("get")
        if refused is not None:
            return Failure(refused)
        if key not in self.objects:
            return Failure(ObjectMissing(key))
        _ = path.write_bytes(self.objects[key])
        return Success(None)

    def _delete(self, key: ObjectKey) -> Result[None, StorageError]:
        _ = self.objects.pop(key, None)
        return Success(None)


class FakeLaunchd:
    """launchd for one agent: `print` succeeds while it is loaded. After a bootout the old process
    takes `exit_takes` seconds of `sleep` to end, and until then launchd still lists the job and
    refuses a bootstrap, as macOS 15.8 does."""

    def __init__(self) -> None:
        self.loaded: bool = False
        self.calls: list[str] = []
        self.refuse: dict[str, Ran] = {}
        self.before: Callable[[str], None] = lambda _verb: None
        self.exit_takes: float = 0.0
        self.clock: float = 0.0
        self._ends: float = 0.0

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    @property
    def ending(self) -> bool:
        return self.clock < self._ends

    @property
    def listed(self) -> bool:
        return self.loaded or self.ending

    def __call__(self, argv: Sequence[str]) -> Ran:
        verb = argv[0]
        self.before(verb)
        self.calls.append(verb)
        if verb == "print":
            return Ran(0 if self.listed else 113, "")
        if verb in self.refuse:
            return self.refuse[verb]
        if verb == "bootstrap":
            assert Path(argv[2]).is_file(), "launchd loads a plist that exists"
            if self.ending:
                return Ran(5, "Bootstrap failed: 5: Input/output error")
            self.loaded = True
            return Ran(0, "")
        if verb == "bootout":
            self.loaded = False
            self._ends = self.clock + self.exit_takes
            return Ran(0, "")
        raise AssertionError(f"unexpected launchctl {argv}")


def archive_of(folder: Path, member: bytes = BINARY_BYTES) -> tuple[Archive, Path]:
    packed = folder / "release.tar.gz"
    with tarfile.open(packed, "w:gz") as bundle:
        info = tarfile.TarInfo("litestream")
        info.size = len(member)
        bundle.addfile(info, io.BytesIO(member))
    digest = hashlib.sha256(packed.read_bytes()).hexdigest()
    return Archive("https://example.test/litestream.tar.gz", digest), packed


class World:
    """One computer with one store, a Mac unless a test says otherwise."""

    def __init__(self, folder: Path, runtime_root: Path) -> None:
        self.bucket: FakeBucket = FakeBucket()
        self.launchd: FakeLaunchd = FakeLaunchd()
        self.downloads: int = 0
        self.clock: datetime = NOW
        self.logged: list[str] = []
        self.replies: dict[str, Result[bytes, str]] = {}
        self.ran: list[list[str]] = []
        self.restore_reply: Ran = Ran(0, "")
        self.restore_configs: list[str] = []
        self.became: list[list[str]] = []
        self.replica_copy: bytes | None = None
        """What a fake `litestream restore` writes to its `-o` path."""
        archive, packed = archive_of(folder)
        self.packed: Path = packed
        data_dir = folder / "data"
        data_dir.mkdir()
        self.deps: replica.Dependencies = replica.Dependencies(
            settings=ReplicaSettings(
                data_dir=data_dir,
                db_file=DB_FILE,
                bucket=BUCKET,
                pointer=POINTER,
                path_prefix=PREFIX,
                runtime=Runtime(
                    runtime_root / "runtime", folder / "agents", "org.example.teahouse.replica"
                ),
            ),
            access=lambda: Success(ACCESS),
            launchd=True,
            uid=501,
            launchctl=self.launchd,
            run_binary=self._run,
            become=lambda argv: self.became.append(list(argv)),
            download=self._download,
            bucket=self.bucket.operations,
            query=lambda _path, route: self.replies.get(route, Failure("no reply")),
            now=lambda: self.clock,
            sleep=self.launchd.sleep,
            archive=archive,
            log=self.logged.append,
        )

    def _download(self, _url: str, target: Path) -> Result[None, str]:
        self.downloads += 1
        _ = target.write_bytes(self.packed.read_bytes())
        return Success(None)

    def _run(self, argv: Sequence[str]) -> Ran:
        self.ran.append(list(argv))
        config = Path(argv[argv.index("-config") + 1])
        assert stat.S_IMODE(config.stat().st_mode) == 0o600
        self.restore_configs.append(config.read_text())
        if self.replica_copy is not None and self.restore_reply.returncode == 0:
            _ = Path(argv[argv.index("-o") + 1]).write_bytes(self.replica_copy)
        return self.restore_reply

    def agent(self, *, uptime: int, last_sync: datetime | None, sync_error: str = "") -> None:
        synced = {} if last_sync is None else {"last_sync_at": last_sync.isoformat()}
        listed = {"path": str(self.deps.store), "status": "replicating"} | synced
        self.replies["/info"] = Success(json.dumps({"uptime_seconds": uptime}).encode())
        self.replies["/list"] = Success(json.dumps({"databases": [listed]}).encode())
        read = {"path": str(self.deps.store)} | ({"error": sync_error} if sync_error else {})
        self.replies["/debug/sync-status"] = Success(json.dumps({"databases": [read]}).encode())

    def pointer(self) -> list[str]:
        return self.bucket.objects[POINTER].decode().splitlines()


def make_world(folder: Path) -> Iterator[World]:
    """The runtime dir sits under /tmp, because pytest's tmp_path puts the control socket past
    macOS's 103-byte limit."""
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ll-") as root:
        yield World(folder, Path(root))


class Terminal:
    """Runs backup operations against a `World`, from JSON as a host's command does."""

    def __init__(self, world: World, data_dir: Path | None = None) -> None:
        self.world: World = world
        self.data_dir: Path = world.deps.settings.data_dir if data_dir is None else data_dir
        self.said: Answer = Answer(0, "", [])

    @property
    def deps(self) -> backup.Dependencies:
        return backup.Dependencies(self.world.deps, READER, self.data_dir)

    def __call__(self, operation: str, **given: str | Path | bool) -> int:
        asked = {name: str(v) if isinstance(v, Path) else v for name, v in given.items()}
        value = BackupInput.model_validate_json(json.dumps({"operation": operation} | asked))
        self.said = run_backup(self.deps, value)
        return self.said.code

    @property
    def text(self) -> str:
        return self.said.output + "\n".join(self.said.errors)


def seed_channels(data_dir: Path, *channels: str) -> None:
    with open_reader(data_dir) as opened, write(opened.session):
        for channel in channels:
            insert(opened.session, channel)


def channels(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as raw:
        return [row[0] for row in raw.execute("SELECT channel_id FROM channels ORDER BY 1")]


def dumped_rows(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as raw:
        return sorted(raw.iterdump())


def store_bytes(folder: Path, name: str, *held: str) -> bytes:
    """A store at the head holding these channels, as Litestream would restore it."""
    home = folder / name
    home.mkdir()
    seed_channels(home, *held)
    with closing(sqlite3.connect(home / DB_FILE)) as raw:
        _ = raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return (home / DB_FILE).read_bytes()


SOURCES = ("replica", "key", "file")


def restore_from(source: str, world: World, *, folder: Path) -> dict[str, str | Path]:
    """The options that restore `world.replica_copy` from each place a copy can come from."""
    assert world.replica_copy is not None
    packed = gzipped(folder, world.replica_copy)
    world.bucket.objects["copy.gz"] = packed.read_bytes()
    options: dict[str, dict[str, str | Path]] = {
        "replica": {},
        "key": {"key": "copy.gz"},
        "file": {"file": packed},
    }
    return options[source]


def gzipped(folder: Path, content: bytes) -> Path:
    file = folder / "download.gz"
    _ = file.write_bytes(gzip.compress(content))
    return file
