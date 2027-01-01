"""The server under test, and the few things a run does to it.

A target is a running server reached at a URL, plus a way to run a program beside it: `docker exec`
for the Docker target this repository's checks use, or any command that does the same on a host,
such as `railway ssh` for a server on Railway. Everything else, from the notes to the kills, goes
through those two.
"""

import base64
import json
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import time
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import httpx
from pydantic import BaseModel

from tools.loadtest.inside import Saved, Tidied, Verified, Whole, pack, pack_keys

STORAGE_IMAGE = "versity/versitygw:v1.12.0@sha256:6c597c8e9f7aa4ea25ebc1c414349949d1b385a08eac84705e1ec2a876bb8158"
DOCKER = shutil.which("docker") or "/usr/bin/docker"
INSIDE = (Path(__file__).parent / "inside.py").read_bytes()
LOADER = (
    "import base64,zlib;exec(zlib.decompress(base64.b64decode("
    + repr(base64.b64encode(zlib.compress(INSIDE)).decode())
    + ")))"
)
"""inside.py in one line of letters, which survives every shell and remote command on the way."""
BUCKET = "load-test"
HEALTHY_SECONDS = 180.0
DATA_DIR = "/data"
PACKED_SAVES = 400
"""Saves per `verify` command. Their packed list stays well under the 128 KB Linux allows in one
argument, and under what a remote command line takes."""


class Shape(BaseModel):
    """What the server's container may use, as Docker's `--cpus` and `--memory` take it."""

    processors: float
    memory: str


class Described(BaseModel):
    """What ran the server, as the results page names it."""

    platform: str
    image: str
    image_id: str | None
    processors_given: float | None
    memory_given: str | None


class Target(Protocol):
    url: str

    def command(self) -> list[str]:
        """The start of a command line that runs a program beside the server, on its disk."""
        ...

    def kill(self) -> None:
        """Every process of the server at once, with no chance to finish a write or upload."""
        ...

    def recover_same_disk(self) -> None:
        """The server starts again on the disk it had."""
        ...

    def can_lose_disk(self) -> bool: ...

    def new_disk(self) -> None:
        """The disk is lost: the server starts on a new, empty one, where it waits, serving and
        backing up nothing, until someone has a token, as a new deployment does. The run then
        restores the backup there itself, through `command`, and sees how that went."""
        ...

    def held_off(self) -> bool | None:
        """After `new_disk`: whether the killed server was seen not to start again on its old disk
        between the kill and the move, so it sent the backup nothing after the kill. None when
        this target cannot tell."""
        ...

    def describe(self) -> Described: ...

    def remove(self) -> list[str]:
        """Tries to delete everything the run made, and names what is left."""
        ...


def run(*command: str, check: bool = True, seconds: float | None = None) -> str:
    """Docker, or a command the operator gave, run directly and never through a shell. Raises
    `subprocess.TimeoutExpired` after `seconds`, if given."""
    done = subprocess.run(  # noqa: S603  # The arguments are this module's own or the operator's.
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        check=check,
        timeout=seconds,
    )
    return done.stdout


def inside(target: Target, *arguments: str) -> list[dict[str, object]]:
    """Runs a command of inside.py beside the server, and reads its JSON lines."""
    printed = run(*inside_command(target, *arguments))
    return [json.loads(line) for line in printed.splitlines() if line.strip()]


def inside_command(target: Target, *arguments: str) -> list[str]:
    return [*target.command(), "python3", "-c", LOADER, *arguments]


def healthy(url: str) -> bool:
    try:
        return httpx.get(f"{url}/health", timeout=5).status_code == httpx.codes.OK
    except httpx.HTTPError:
        return False


def wait_until_healthy(url: str) -> None:
    until = time.monotonic() + HEALTHY_SECONDS
    while not healthy(url):
        if time.monotonic() > until:
            raise RuntimeError(f"the server was not healthy after {HEALTHY_SECONDS:g} s")
        time.sleep(0.25)


def verify(target: Target, saves: Sequence[Saved], *, data_dir: str = DATA_DIR) -> Verified:
    """Every save looked up in the store in `data_dir`, a few hundred to a command."""
    store_found = True
    checked = 0
    missing: list[str] = []
    for start in range(0, len(saves), PACKED_SAVES):
        packed = pack(list(saves[start : start + PACKED_SAVES]))
        printed = run(*inside_command(target, "verify", data_dir, packed))
        part = Verified.model_validate_json(printed.splitlines()[-1])
        store_found = store_found and part.store_found
        checked += part.checked
        missing += part.missing
    return Verified(store_found=store_found, checked=checked, missing=missing)


def tidy(target: Target, keys: Sequence[str]) -> int:
    """Deletes the notes under `keys`, a few hundred to a command. Returns how many there were."""
    deleted = 0
    for start in range(0, len(keys), PACKED_SAVES):
        printed = run(
            *inside_command(target, "tidy", pack_keys(keys[start : start + PACKED_SAVES]))
        )
        deleted += Tidied.model_validate_json(printed.splitlines()[-1]).deleted
    return deleted


def whole(target: Target, *, data_dir: str = DATA_DIR) -> Whole:
    printed = run(*inside_command(target, "whole", data_dir))
    return Whole.model_validate_json(printed.splitlines()[-1])


class DockerTarget:
    """The company guide's setup in Docker: one container with the server and its backup, a volume
    for /data, and an S3 server beside it in a container of its own. Everything has a name of its
    own, and only that is deleted at the end."""

    def __init__(self, image: str, shape: Shape, *, env_file: Path | None = None) -> None:
        self.image: str = image
        self.shape: Shape = shape
        self.env_file: Path | None = env_file
        self.name: str = f"loadtest-{secrets.token_hex(4)}"
        self.network: str = f"{self.name}-net"
        self.storage: str = f"{self.name}-storage"
        self.server: str = f"{self.name}-library"
        self.volumes: list[str] = []
        self.started_before_kill: str | None = None
        self.state_at_move: str | None = None
        self.port: int = _free_port()
        self.url: str = f"http://127.0.0.1:{self.port}"

    @property
    def environment(self) -> list[str]:
        settings = {
            "S3_BUCKET": BUCKET,
            "S3_ENDPOINT": f"http://{self.storage}:7070",
            "S3_REGION": "us-east-1",
            "S3_ACCESS_KEY_ID": "load",
            "S3_SECRET_ACCESS_KEY": "load-secret",
        }
        given = [] if self.env_file is None else ["--env-file", str(self.env_file)]
        return [*given, *(part for n, v in settings.items() for part in ("--env", f"{n}={v}"))]

    def start(self) -> None:
        _ = run(DOCKER, "network", "create", self.network)
        _ = run(
            DOCKER,
            *("run", "--detach", "--name", self.storage, "--network", self.network),
            *("--env", "ROOT_ACCESS_KEY=load", "--env", "ROOT_SECRET_KEY=load-secret"),
            *("--entrypoint", "sh", STORAGE_IMAGE),
            *("-c", f"mkdir -p /srv/s3/{BUCKET} && exec versitygw posix /srv/s3"),
        )
        self._serve(self._new_volume())

    def _new_volume(self) -> str:
        volume = f"{self.name}-data-{len(self.volumes)}"
        _ = run(DOCKER, "volume", "create", volume)
        self.volumes.append(volume)
        return volume

    def _serve(self, volume: str) -> None:
        """The server waits, as the guide says, until someone has a token."""
        _ = run(DOCKER, "rm", "--force", self.server, check=False)
        _ = run(
            DOCKER,
            *("run", "--detach", "--name", self.server, "--network", self.network),
            *("--cpus", f"{self.shape.processors:g}", "--memory", self.shape.memory),
            *("--publish", f"127.0.0.1:{self.port}:8000", "--volume", f"{volume}:{DATA_DIR}"),
            *self.environment,
            self.image,
        )

    def command(self) -> list[str]:
        return [DOCKER, "exec", self.server]

    def _state(self) -> str:
        """Whether the container runs, and when it last started: any start changes it."""
        found = run(
            *(DOCKER, "inspect", "--format", "{{.State.Running}} {{.State.StartedAt}}"),
            self.server,
            check=False,
        )
        return found.strip()

    def kill(self) -> None:
        self.started_before_kill = self._state().partition(" ")[2] or None
        _ = run(DOCKER, "kill", "--signal", "KILL", self.server)

    def recover_same_disk(self) -> None:
        _ = run(DOCKER, "start", self.server)

    def can_lose_disk(self) -> bool:
        return True

    def new_disk(self) -> None:
        self.state_at_move = self._state()
        self._serve(self._new_volume())

    def held_off(self) -> bool | None:
        if self.started_before_kill is None or self.state_at_move is None:
            return None
        return self.state_at_move == f"false {self.started_before_kill}"

    def describe(self) -> Described:
        found = run(DOCKER, "image", "inspect", "--format", "{{.Id}}", self.image, check=False)
        return Described(
            platform="docker",
            image=self.image,
            image_id=found.strip() or None,
            processors_given=self.shape.processors,
            memory_given=self.shape.memory,
        )

    def remove(self) -> list[str]:
        for container in (self.server, self.storage):
            _ = run(DOCKER, "rm", "--force", "--volumes", container, check=False)
        for volume in self.volumes:
            _ = run(DOCKER, "volume", "rm", "--force", volume, check=False)
        _ = run(DOCKER, "network", "rm", self.network, check=False)
        named = f"name={self.name}"
        left: list[str] = []
        for kind, field in (
            ("ps", "{{.Names}}"),
            ("volume", "{{.Name}}"),
            ("network", "{{.Name}}"),
        ):
            listing = ("ps", "--all") if kind == "ps" else (kind, "ls")
            try:
                listed = run(DOCKER, *listing, "--filter", named, "--format", field)
            except subprocess.CalledProcessError:
                left.append(f"unknown: Docker could not list its {kind} entries")
                continue
            left += [line for line in listed.splitlines() if line.strip()]
        return left


class RemoteTarget:
    """A server the operator deployed, such as on Railway. The run reaches it at `url`, runs
    programs beside it with `exec`, and does to it only what the operator's commands say."""

    def __init__(
        self,
        url: str,
        *,
        exec_command: str,
        image: str,
        kill_command: str | None,
        restart_command: str | None,
        new_disk_command: str | None,
        held_off_command: str | None = None,
    ) -> None:
        self.url: str = url.rstrip("/")
        self.exec: list[str] = shlex.split(exec_command)
        self.image: str = image
        self.kill_command: list[str] = (
            [*self.exec, "kill", "-KILL", "-1"]
            if kill_command is None
            else shlex.split(kill_command)
        )
        self.restart_command: list[str] | None = (
            None if restart_command is None else shlex.split(restart_command)
        )
        self.new_disk_command: list[str] | None = (
            None if new_disk_command is None else shlex.split(new_disk_command)
        )
        self.held_off_command: list[str] | None = (
            None if held_off_command is None else shlex.split(held_off_command)
        )

    def command(self) -> list[str]:
        return list(self.exec)

    def kill(self) -> None:
        # The default kills every process it may, and with them the connection it came in on, so
        # its exit says nothing.
        _ = run(*self.kill_command, check=False)

    def recover_same_disk(self) -> None:
        """Without a restart command, the host's own restart after a crash does it."""
        if self.restart_command is not None:
            _ = run(*self.restart_command)

    def can_lose_disk(self) -> bool:
        return self.new_disk_command is not None

    def new_disk(self) -> None:
        if self.new_disk_command is None:
            raise RuntimeError("no --new-disk-command was given")
        _ = run(*self.new_disk_command)

    def held_off(self) -> bool | None:
        """The operator's command answers, by exiting with 0, that the old server did not start
        again on its old disk after the kill."""
        if self.held_off_command is None:
            return None
        done = subprocess.run(  # noqa: S603  # The operator's own command.
            self.held_off_command, stdin=subprocess.DEVNULL, check=False
        )
        return done.returncode == 0

    def describe(self) -> Described:
        return Described(
            platform="remote",
            image=self.image,
            image_id=None,
            processors_given=None,
            memory_given=None,
        )

    def remove(self) -> list[str]:
        """The run made nothing of its own here: the operator deployed the server, and deletes it."""
        return []


def _free_port() -> int:
    """A port kept for the whole run, so the callers find the server again after a restart."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def client_facts() -> dict[str, object]:
    """The computer the callers run on, named by its kind, never by its name."""
    model = "unknown"
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for line in cpuinfo.read_text().splitlines():
            if line.startswith("model name"):
                model = line.partition(":")[2].strip()
                break
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    return {
        "processor_model": model,
        "processors": os.cpu_count(),
        "memory_bytes": memory,
        "system": os.uname().sysname,
    }
