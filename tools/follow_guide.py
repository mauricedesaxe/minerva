#!/usr/bin/env python3
"""Follow docs/company.md and docs/company-restore.md word for word, with the image that was just built.

It writes the guide's files and runs its commands in the guide's order, losing the server and
bringing it back included. Between them it calls the server as a person's agent would. An S3 server
in a container stands in for the storage, so only that file's values are replaced.

It needs Docker, the image under the name in the guide, and port 8000. Everything it makes has a
name of its own, and only that is deleted. Usage: tools/follow_guide.py
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterator
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path

ROOT = Path(__file__).parents[1]
GUIDE = ROOT / "docs" / "company.md"
RESTORE = ROOT / "docs" / "company-restore.md"
AFTER_RESTORE = "## Keep it healthy"
STORAGE_IMAGE = "versity/versitygw:v1.12.0@sha256:6c597c8e9f7aa4ea25ebc1c414349949d1b385a08eac84705e1ec2a876bb8158"
DOCKER = shutil.which("docker") or "/usr/bin/docker"
BLOCK = re.compile(r"^```\w+ (\S+)\n(.*?)^```$", re.DOTALL | re.MULTILINE)
TOKEN = re.compile(r"lzl_[\w-]+")
IMAGE = re.compile(r"ghcr\.io/mauricedesaxe/lazar-library:[\w.]+")
DRILL = re.compile(r"Saved last, in drill-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\.")
REPLICA = re.compile(r"lazar-library/replica-\w+")
NOBODY_YET = "Nobody has a token yet"

type Json = dict[str, object]


def guide_text() -> str:
    """The guide with its restore drills where it links to them, so the commands run in reading order."""
    before, after = GUIDE.read_text().split(AFTER_RESTORE)
    return f"{before}{RESTORE.read_text()}\n{AFTER_RESTORE}{after}"


def check(what: str, *, passed: bool) -> None:
    print(f"{'ok  ' if passed else 'FAIL'} {what}", flush=True)
    if not passed:
        raise SystemExit(1)


def docker(*arguments: str) -> str:
    done = subprocess.run(  # noqa: S603  # Fixed commands.
        [DOCKER, *arguments], stdout=subprocess.PIPE, text=True, check=True
    )
    return done.stdout.strip()


def built_image() -> str:
    """The guide names the version of this source, and that image is here already. Otherwise Docker
    would fetch a published one, and this would check that instead."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    image = f"ghcr.io/mauricedesaxe/lazar-library:{version}"
    named = set(IMAGE.findall(guide_text()))
    check(f"the guide names only {image}", passed=named == {image})
    return docker("image", "inspect", "--format", "{{.Id}}", image)


class Server:
    """The guide's folder, and the server its commands start."""

    def __init__(self, home: Path, *, project: str, blocks: list[tuple[str, str]]) -> None:
        self.folder: Path = home / "company-library"
        self.env: dict[str, str] = {
            name: value for name, value in os.environ.items() if not name.startswith("COMPOSE_")
        }
        self.env |= {"HOME": str(home), "COMPOSE_PROJECT_NAME": project}
        # Docker looks for its Compose plugin under HOME, which is the guide's own here.
        self.env["DOCKER_CONFIG"] = os.environ.get("DOCKER_CONFIG", f"{Path.home()}/.docker")
        self.blocks: list[tuple[str, str]] = blocks

    def write(self, name: str, *, instead: dict[str, str] | None = None) -> None:
        [text] = [text for label, text in self.blocks if label == name]
        for old, new in (instead or {}).items():
            text, found = re.subn(old, new, text, flags=re.MULTILINE)
            check(f"the guide's {name} has {old}", passed=found == 1)
        _ = (self.folder / name).write_text(text)

    def commands(self, label: str) -> list[str]:
        found = [text for name, text in self.blocks if name == label]
        check(f"the guide has {label} commands", passed=bool(found))
        return found

    def run(self, commands: str, *, refused: str | None = None) -> str:
        """What the commands print. With `refused`, they have to fail and say that."""
        print(f"$ {commands.strip()}", flush=True)
        where = self.folder if self.folder.is_dir() else self.folder.parent
        done = subprocess.run(  # noqa: S603  # The guide's own commands.
            ["/bin/bash", "-euo", "pipefail", "-c", commands],
            cwd=where,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=None if refused is None else subprocess.STDOUT,
            text=True,
            check=False,
        )
        print(TOKEN.sub("lzl_...", done.stdout), flush=True)
        if refused is None:
            check(f"exit code {done.returncode}", passed=done.returncode == 0)
        else:
            check(f"refused: {refused}", passed=done.returncode != 0 and refused in done.stdout)
        return done.stdout

    def follow(self, label: str) -> str:
        return "".join(self.run(commands) for commands in self.commands(label))


def call(token: str, tool: str, **arguments: object) -> Json | None:
    """The tool's answer, or None when the token is refused."""
    body: Json = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    with closing(HTTPConnection("127.0.0.1", 8000, timeout=30)) as server:
        server.request("POST", "/mcp", json.dumps(body), headers)
        answer = server.getresponse()
        if answer.status == 401:
            return None
        check(f"{tool} answers with {answer.status}", passed=answer.status == 200)
        result: dict[str, Json] = json.load(answer)["result"]
    check(f"{tool} works", passed=not result.get("isError"))
    return result["structuredContent"]


def may_call(token: str) -> bool:
    return call(token, "list", collection="note") is not None


def tokens(printed: str) -> list[str]:
    found: list[str] = TOKEN.findall(printed)
    return found


def save(token: str, name: str, *, by: str) -> None:
    saved = call(
        token,
        "save",
        request_key=name,
        collection="note",
        key=f"idea:{name}",
        title=name,
        text=_text(name),
        data={"kind": "idea"},
    )
    check(f"{by} saves {name}", passed=saved is not None and saved["saved_by"] == by)


def check_note(token: str, name: str, *, by: str) -> None:
    note = call(token, "read", collection="note", key=f"idea:{name}") or {}
    check(
        f"{name} is back word for word, saved by {by}",
        passed=(note.get("text"), note.get("saved_by")) == (_text(name), by),
    )


def _text(name: str) -> str:
    return f"The teahouse tries {name}."


def check_drill(printed: str) -> None:
    """The guide saves a note and prints it, then prints it again from the backup. The whole record
    has to match, its version and time included, so an earlier note under that key does not pass."""
    records: list[Json] = []
    at = 0
    while (at := printed.find("{", at)) >= 0:
        record, at = json.JSONDecoder().raw_decode(printed, at)
        if "key" in record:
            records.append(record)
    check("the drill prints a note twice", passed=len(records) == 2)
    saved, kept = records
    check("its text names this drill", passed=bool(DRILL.fullmatch(str(saved["text"]))))
    check("the backup has that very note", passed=kept == saved)


def callers(folder: Path) -> dict[str, tuple[str, bool]]:
    """Each name in the list of people, with its kind and whether it was removed."""
    listed = json.loads((folder / "people.json").read_text())["callers"]
    return {row["name"]: (row["kind"], row["removed_at"] is not None) for row in listed}


@contextmanager
def running_storage(name: str) -> Iterator[str]:
    """Listens on Docker's own network only. Yields the address that containers reach it at."""
    gateway = docker(
        "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"
    )
    made = docker(
        *("create", "--name", name, "--publish", f"{gateway}::7070"),
        *("--env", "ROOT_ACCESS_KEY=guide", "--env", "ROOT_SECRET_KEY=guide-secret"),
        *("--entrypoint", "sh", STORAGE_IMAGE),
        *("-c", "mkdir -p /srv/s3/company-library && exec versitygw posix /srv/s3"),
    )
    try:
        _ = docker("start", made)
        yield f"http://{docker('port', made, '7070/tcp').splitlines()[0]}"
    finally:
        _ = docker("rm", "--force", "--volumes", made)


@contextmanager
def written_server(home: Path, *, project: str, storage: str) -> Iterator[Server]:
    """The guide's folder and its first two files, before anything runs."""
    server = Server(home, project=project, blocks=BLOCK.findall(guide_text()))
    _ = server.run(server.commands("setup")[0])
    server.write("compose.yaml", instead={r"^(    image: \S+)$": r"\1\n    pull_policy: never"})
    server.write(
        "library.env",
        instead={
            r"^S3_ENDPOINT=.*$": f"S3_ENDPOINT={storage}",
            r"^S3_REGION=.*$": "S3_REGION=us-east-1",
            r"^S3_ACCESS_KEY_ID=.*$": "S3_ACCESS_KEY_ID=guide",
            r"^S3_SECRET_ACCESS_KEY=.*$": "S3_SECRET_ACCESS_KEY=guide-secret",
        },
    )
    try:
        yield server
    finally:
        _ = server.run("docker compose down --volumes")


def start_before_anyone_has_a_token(server: Server, storage: str) -> None:
    """The guide's warning, that a server started too early must not begin a backup."""
    _ = server.run("docker compose up --detach")
    deadline = time.monotonic() + 30
    while NOBODY_YET not in server.run("docker compose logs library 2>&1"):
        check("it says that nobody has a token", passed=time.monotonic() < deadline)
        time.sleep(1)
    _ = server.run("curl --silent --show-error http://127.0.0.1:8000/health", refused="curl: (")
    kept = docker("exec", storage, "ls", "-A", "/srv/s3/company-library")
    check("nothing is in the bucket", passed=not kept)


def set_up(server: Server, image: str) -> str:
    _, start, look, keep_list = server.commands("setup")
    [ada] = tokens(server.run(start))
    running = server.run(
        "docker inspect --format '{{.Image}}' $(docker compose ps --quiet library)"
    )
    check("it runs the image that was built here", passed=running.strip() == image)
    said = server.run(look)
    check("the server is healthy", passed='{"status":"ok"}' in said)
    check("the first upload is done", passed="Last upload: 2" in said)
    _ = server.run(keep_list)
    first = {"ada": ("person", False)}
    check("the list has the first person", passed=callers(server.folder) == first)
    return ada


def follow(server: Server, *, storage: str, image: str) -> None:
    start_before_anyone_has_a_token(server, storage)
    ada = set_up(server, image)
    save(ada, "mint-tea", by="ada")
    check("a search finds it", passed="idea:mint-tea" in str(call(ada, "search", query="mint")))

    add, replace, remove, keep_list = server.commands("people")
    lost, robot = tokens(server.run(add))
    save(lost, "oat-milk", by="grace")
    save(robot, "green-tea", by="research-bot")
    [grace] = tokens(server.run(replace))
    check("the new token works", passed=may_call(grace))
    check("the token it replaced is refused", passed=not may_call(lost))
    _ = server.run(remove)
    check("a removed person is refused", passed=not may_call(grace))
    check("the agent still works", passed=may_call(robot))
    _ = server.run(keep_list)
    people = callers(server.folder)
    everyone = {
        "ada": ("person", False),
        "grace": ("person", True),
        "research-bot": ("agent", False),
    }
    check("the list of people is complete", passed=people == everyone)
    _ = server.run("docker compose stop library")
    _ = server.run(keep_list, refused="not running")
    check("a list that failed leaves the earlier one", passed=callers(server.folder) == people)
    _ = server.run("docker compose up --detach --wait")

    check("the drill lists the note", passed="idea:mint-tea" in server.follow("drill"))
    _ = server.run(
        "docker compose exec library lazar-library backup restore --replace",
        refused="another restore",
    )

    [before] = set(REPLICA.findall(server.run("docker compose exec library wait-for-backup")))
    save(ada, "last-orders", by="ada")
    # It saves right before the stop, so only an orderly stop can have uploaded that note.
    check_drill(server.follow("lose"))
    _ = server.follow("delete")

    again, robot_again = tokens(server.follow("recover"))
    [after] = set(REPLICA.findall(server.follow("finish")))
    check(f"a new backup began: {before}, then {after}", passed=after > before)
    check(
        "the lost tokens are refused",
        passed=not any(may_call(old) for old in (ada, grace, lost, robot)),
    )
    check_note(again, "mint-tea", by="ada")
    check_note(again, "oat-milk", by="grace")
    check_note(robot_again, "green-tea", by="research-bot")
    check_note(robot_again, "last-orders", by="ada")
    _ = server.run(keep_list)
    check("everyone is who they were", passed=callers(server.folder) == everyone)
    _ = server.run(
        "docker compose exec library lazar-library access add grace --new-token",
        refused="a removed name is never used again",
    )
    save(again, "after-the-loss", by="ada")


def main() -> int:
    began = time.monotonic()
    image = built_image()
    name = f"company-guide-{secrets.token_hex(4)}"
    storage = f"{name}-storage"
    with (
        tempfile.TemporaryDirectory() as home,
        running_storage(storage) as address,
        written_server(Path(home), project=name, storage=address) as server,
    ):
        follow(server, storage=storage, image=image)
    print(f"The guide works as written, in {time.monotonic() - began:.0f} s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
