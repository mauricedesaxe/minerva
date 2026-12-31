"""What replication is made of: its settings, its local files, its errors, and the texts Litestream
and launchd read."""

import json
import platform
import plistlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import NewType

from returns.result import Failure, Result, Success

from lazar_library.object_storage import Bucket, ObjectKey, StorageAccess, StorageError
from lazar_library.object_storage import describe as describe_storage

VERSION = "0.5.17"

SOCKET_LIMIT = 103
"""macOS refuses to bind a Unix socket whose path exceeds 103 bytes. Linux allows four more."""

SNAPSHOT_RETENTION = "336h"
"""Fourteen days of daily snapshots, the window a point-in-time restore can reach."""


@dataclass(frozen=True)
class Archive:
    url: str
    sha256: str


def _release(system: str, sha256: str) -> Archive:
    name = f"litestream-{VERSION}-{system}.tar.gz"
    return Archive(
        f"https://github.com/benbjohnson/litestream/releases/download/v{VERSION}/{name}", sha256
    )


RELEASES: dict[tuple[str, str], Archive] = {
    ("darwin", "arm64"): _release(
        "darwin-arm64", "e211f68ff7658d19f193f2914417afdf8f89a053ff8f263e5d6b3b1d3bbc7b08"
    ),
    ("darwin", "x86_64"): _release(
        "darwin-x86_64", "891875af09db152e93a4b31a8a79f538ce7ce702c132803cfe0a831e7cb1b7db"
    ),
    ("linux", "aarch64"): _release(
        "linux-arm64", "f8ca4a050095c1efbda2c4365172e61bf9d955ea0d9ac42f448b52e51819baa5"
    ),
    ("linux", "x86_64"): _release(
        "linux-x86_64", "cfb371176d164437ae869f8351cfde49bd1804ae71c61923f75c9cba9c9c006d"
    ),
}
"""By `sys.platform` and `platform.machine()`, with the sha256 GitHub publishes for each asset."""


ReplicaPath = NewType("ReplicaPath", str)
"""A prefix inside the bucket that one store's history replicates to."""


@dataclass(frozen=True)
class Runtime:
    """Where Litestream's own files live: outside every checkout, so a moved or stale checkout
    cannot break replication. The config holds the storage key, so the dir is 0700 and the config
    0600."""

    root: Path
    agents: Path
    """The user's LaunchAgents folder. Only macOS uses it."""
    label: str
    """The background job's launchd label."""

    @property
    def binary(self) -> Path:
        return self.root / f"litestream-{VERSION}"

    @property
    def config(self) -> Path:
        return self.root / "litestream.yml"

    @property
    def socket(self) -> Path:
        return self.root / "litestream.sock"

    @property
    def log(self) -> Path:
        return self.root / "litestream.log"

    @property
    def lock(self) -> Path:
        """Locked while `backup run` replicates, and while a restore replaces the store."""
        return self.root / "lock"

    @property
    def last_path(self) -> Path:
        """What the config said when `uninstall` deleted it, without the key."""
        return self.root / "last-path"

    @property
    def hold(self) -> Path:
        """Present while replication must stay off: after `uninstall`, and while a restore
        swaps the store. It holds the reason. Only a new start removes it."""
        return self.root / "hold"

    @property
    def plist(self) -> Path:
        return self.agents / f"{self.label}.plist"


@dataclass(frozen=True)
class ReplicaSettings:
    """Which store replicates, and the names its replication goes by. The host picks them all."""

    data_dir: Path
    db_file: str
    bucket: Bucket
    pointer: ObjectKey
    """The object that names the current replica path."""
    path_prefix: str
    """What a replica path starts with. A UTC time follows it."""
    runtime: Runtime

    def __post_init__(self) -> None:
        if not self.data_dir.is_absolute():
            raise ValueError("the data dir must be absolute, as launchd starts elsewhere")

    @property
    def store(self) -> Path:
        return self.data_dir / self.db_file


@dataclass(frozen=True)
class Ran:
    returncode: int
    output: str


@dataclass(frozen=True)
class DownloadFailed:
    url: str
    detail: str


@dataclass(frozen=True)
class ChecksumMismatch:
    expected: str
    actual: str


@dataclass(frozen=True)
class NoRelease:
    """Litestream publishes no pinned build for this computer."""


@dataclass(frozen=True)
class NoBackgroundJob:
    """The background job is a launchd agent, so only macOS has one."""


@dataclass(frozen=True)
class Busy:
    by: str


@dataclass(frozen=True)
class AnotherStore:
    store: str
    root: Path


@dataclass(frozen=True)
class NotReplicated:
    """The command was asked about a store other than the one that replicates."""

    replicated: Path


@dataclass(frozen=True)
class AgentFailed:
    command: str
    detail: str


@dataclass(frozen=True)
class SocketTooLong:
    path: Path


@dataclass(frozen=True)
class BadPointer:
    text: str
    path_prefix: str


@dataclass(frozen=True)
class RestoreFailed:
    detail: str


BinaryError = DownloadFailed | ChecksumMismatch | NoRelease
ReplicaError = (
    BinaryError
    | NoBackgroundJob
    | Busy
    | AnotherStore
    | NotReplicated
    | AgentFailed
    | SocketTooLong
    | BadPointer
    | RestoreFailed
    | StorageError
)


def describe(error: ReplicaError) -> str:
    """A one-line reason. It never carries a credential value."""
    match error:
        case DownloadFailed() | ChecksumMismatch() | NoRelease():
            return _describe_binary(error)
        case NoBackgroundJob():
            return (
                "the background job is for macOS only. Elsewhere, keep `backup run` running with "
                + "your service manager, such as systemd"
            )
        case Busy(by):
            return f"{by} is busy with the store. Stop it, or wait for it to end"
        case AnotherStore(store, root):
            return (
                f"the backup in {root} belongs to {store}. Give this store a backup folder and "
                + "label of its own, or run `backup uninstall` if that store moved"
            )
        case NotReplicated(replicated):
            return (
                f"replication runs only for {replicated}. Drill with a `backup` restore with a "
                + "`target` path instead"
            )
        case AgentFailed(command, detail):
            return f"{command} failed: {detail}"
        case SocketTooLong(path):
            return f"the control socket path {path} is longer than {SOCKET_LIMIT} bytes"
        case BadPointer(text, prefix):
            return f"{text!r} is not a replica path like {prefix}20261021T080000Z"
        case RestoreFailed(detail):
            return f"litestream restore failed: {detail}"
        case _:
            return describe_storage(error)


def _describe_binary(error: BinaryError) -> str:
    match error:
        case DownloadFailed(url, detail):
            return f"downloading Litestream from {url} failed: {detail}"
        case ChecksumMismatch(expected, actual):
            return f"the Litestream download hashed {actual}, not the pinned {expected}"
        case NoRelease():
            return f"Litestream {VERSION} has no build for {sys.platform} {platform.machine()}"


@dataclass(frozen=True)
class Pointer:
    """What the pointer object holds: the replica path, and the store that replicates to it."""

    path: ReplicaPath
    store: str

    def render(self) -> str:
        return f"{self.path}\n{self.store}\n"


def parse_pointer(text: str, *, path_prefix: str) -> Result[Pointer, ReplicaError]:
    lines = text.splitlines()
    if len(lines) != 2:
        return Failure(BadPointer(" | ".join(lines), path_prefix))
    return parse_path(lines[0], path_prefix=path_prefix).map(lambda path: Pointer(path, lines[1]))


_STAMP = re.compile(r"[0-9]{8}T[0-9]{6}Z")


def parse_path(text: str, *, path_prefix: str) -> Result[ReplicaPath, ReplicaError]:
    """A replica path as `install` names one, so a pointer or a flag can never aim a restore at
    another prefix of the bucket."""
    if text.startswith(path_prefix) and _STAMP.fullmatch(text.removeprefix(path_prefix)):
        return Success(ReplicaPath(text))
    return Failure(BadPointer(text, path_prefix))


_STORE_LINE = "  - path: "
_PATH_LINE = "      path: "


def render_config(settings: ReplicaSettings, access: StorageAccess, *, path: ReplicaPath) -> str:
    """Litestream's YAML, with every string quoted so no character in a key can break it. Litestream
    runs with `-no-expand-env`, so a `$` in a key stays literal.

    A host that upgrades keeps its running job only while these bytes stay the same."""
    region = access.region
    lines = [
        "socket:",
        "  enabled: true",
        f"  path: {_quoted(str(settings.runtime.socket))}",
        "snapshot:",
        "  interval: 24h",
        f"  retention: {SNAPSHOT_RETENTION}",
        "logging:",
        "  level: warn",
        "  stderr: true",
        "dbs:",
        f"{_STORE_LINE}{_quoted(str(settings.store))}",
        "    replica:",
        "      type: s3",
        f"      bucket: {_quoted(settings.bucket)}",
        f"{_PATH_LINE}{_quoted(path)}",
    ]
    if access.endpoint is not None:
        lines.append(f"      endpoint: {_quoted(access.endpoint)}")
    lines.append(f"      region: {region if region == 'auto' else _quoted(region)}")
    if access.path_style:
        lines.append("      force-path-style: true")
    lines += [
        f"      access-key-id: {_quoted(access.access_key_id)}",
        f"      secret-access-key: {_quoted(access.secret_access_key)}",
        "",
    ]
    return "\n".join(lines)


def _quoted(text: str) -> str:
    """JSON's quoting, which YAML reads too, except for the surrogate pairs JSON makes of a
    character beyond U+FFFF."""
    inner = "".join(char if ord(char) > 0xFFFF else json.dumps(char)[1:-1] for char in text)
    return f'"{inner}"'


def configured(text: str) -> tuple[str, str] | None:
    """The replica path and the store a rendered config names, or None for a file this module did
    not write."""
    found = [
        next((line.removeprefix(start) for line in text.splitlines() if line.startswith(start)), "")
        for start in (_PATH_LINE, _STORE_LINE)
    ]
    try:
        path, store = (json.loads(value) for value in found)
    except json.JSONDecodeError:
        return None
    return (path, store) if isinstance(path, str) and isinstance(store, str) else None


NO_OTHER_ENDPOINT = {"AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"}
"""Litestream's environment. Its AWS client otherwise takes an endpoint from the user's own AWS
settings when the config names none, and the store would go there while the pointer goes to AWS."""


def render_plist(runtime: Runtime, *, endpoint: str | None) -> bytes:
    """`KeepAlive` restarts Litestream whenever it exits, and `RunAtLoad` starts it at login. With an
    endpoint, a host that upgrades keeps its running job only while these bytes stay the same."""
    agent: dict[str, object] = {
        "Label": runtime.label,
        "ProgramArguments": replicate_command(runtime),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": str(runtime.log),
        "StandardErrorPath": str(runtime.log),
    }
    if endpoint is None:
        agent["EnvironmentVariables"] = NO_OTHER_ENDPOINT
    return plistlib.dumps(agent)


def replicate_command(runtime: Runtime) -> list[str]:
    return [str(runtime.binary), "replicate", "-config", str(runtime.config), "-no-expand-env"]
