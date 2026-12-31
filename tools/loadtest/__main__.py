"""Load test a served library. Run from the repository's root:

    uv run python -m tools.loadtest run --notes 10000,100000 --durability --out results.json
    uv run python -m tools.loadtest remote --url https://library.example.com \\
        --exec "railway ssh --" --image ghcr.io/owner/lazar-library@sha256:... \\
        --disposable-id <the mark left on its disk> --out results.json
    uv run python -m tools.loadtest ci --out results.json
    uv run python -m tools.loadtest report results.json --out docs/load-test-results.md

`run` and `ci` start the image in Docker with an S3 server beside it. `remote` drives a server
someone deployed for it, and does to it only what its commands say, once its disk carries the
mark given with --disposable-id. Each seeds invented notes, drives
callers at each pace, and with --durability kills the server twice. `report` writes the page only
from runs that may be published; with --diagnostic it writes any run, under a heading that says it
may not be. docs/load-test.md says what each number means. A run exits with 1 when it may not be
published, and with 2 when it could not delete what it made.
"""

import argparse
import secrets
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, ClassVar, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, HttpUrl

from tools.loadtest import scenarios
from tools.loadtest.drive import Pace
from tools.loadtest.measure import Facts, Results
from tools.loadtest.report import TARGET_NOTES, broken, page
from tools.loadtest.target import (
    DockerTarget,
    RemoteTarget,
    Shape,
    Target,
    client_facts,
    inside,
)

ROOT = Path(__file__).parents[2]
GIT = shutil.which("git") or "/usr/bin/git"
DEFAULTS: dict[str, dict[str, str]] = {
    "run": {"notes": "10000", "callers": "10,50,200,1000", "seconds": "120", "kill_at": "20"},
    "remote": {"notes": "10000", "callers": "10,50,200,1000", "seconds": "120", "kill_at": "20"},
    "ci": {"notes": "2000", "callers": "10,50", "seconds": "30", "kill_at": "10"},
}


def _listed(value: object) -> object:
    return [part.strip() for part in value.split(",")] if isinstance(value, str) else value


Counts = Annotated[list[Annotated[int, Field(ge=1)]], BeforeValidator(_listed), Field(min_length=1)]


class RunOptions(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    notes: Counts
    callers: Counts
    pace: Annotated[list[Pace], BeforeValidator(_listed), Field(min_length=1)]
    seconds: float = Field(gt=0)
    mode: Literal["local", "keyword", "semantic"]
    durability: bool
    durability_callers: int = Field(ge=1)
    durability_seconds: float = Field(gt=0)
    kill_at: float = Field(gt=0)
    strict: bool
    """Any failed call stops publishing, as in the short check on every pull request."""
    lose_one: bool = False
    """Deletes one confirmed save before durability A looks, to show that a loss is caught. Only
    for a server the run started itself."""
    cost_usd: float | None = Field(default=None, ge=0)
    out: Path


class DockerOptions(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    image: str = Field(min_length=1)
    processors: float = Field(gt=0)
    memory: str = Field(pattern=r"^\d+[kmg]$")
    server_env_file: Path | None = None
    """Settings for the server, such as a provider's key for search by meaning. Passed to Docker as
    a file, so they are never on a command line or in the results."""
    keep: bool


LOOPBACK = {"127.0.0.1", "localhost", "[::1]"}


def _private_in_transit(url: HttpUrl) -> HttpUrl:
    """Tokens go to the address, so only a server on this computer may be reached without TLS."""
    if url.scheme != "https" and url.host not in LOOPBACK:
        raise ValueError("a server on another computer must be reached over https")
    return url


class RemoteOptions(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    url: Annotated[HttpUrl, AfterValidator(_private_in_transit)]
    exec_command: str = Field(min_length=1)
    disposable_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,}$")
    """What the server's disk must hold in /data/.loadtest-disposable before anything is written,
    killed or deleted: that whoever set it up made it for this."""
    image: str = Field(min_length=1)
    kill_command: str | None = None
    restart_command: str | None = None
    new_disk_command: str | None = None
    held_off_command: str | None = None


def parse_arguments(command: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m tools.loadtest", description=__doc__, allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, defaults in DEFAULTS.items():
        one = commands.add_parser(name, allow_abbrev=False)
        _ = one.add_argument("--notes", default=defaults["notes"])
        _ = one.add_argument("--callers", default=defaults["callers"])
        _ = one.add_argument("--pace", default="normal,nonstop")
        _ = one.add_argument("--seconds", default=defaults["seconds"])
        _ = one.add_argument("--mode", default="local")
        _ = one.add_argument("--durability", action="store_true", default=name == "ci")
        _ = one.add_argument("--durability-callers", default="20" if name == "ci" else "50")
        _ = one.add_argument("--durability-seconds", default="30" if name == "ci" else "60")
        _ = one.add_argument("--kill-at", default=defaults["kill_at"])
        _ = one.add_argument("--strict", action="store_true", default=name == "ci")
        _ = one.add_argument("--cost-usd", default=None)
        _ = one.add_argument("--out", required=True)
        if name == "remote":
            _ = one.add_argument("--url", required=True)
            _ = one.add_argument("--exec", dest="exec_command", required=True)
            _ = one.add_argument("--disposable-id", required=True)
            _ = one.add_argument("--image", required=True)
            _ = one.add_argument("--kill-command")
            _ = one.add_argument("--restart-command")
            _ = one.add_argument("--new-disk-command")
            _ = one.add_argument("--held-off-command")
        else:
            _ = one.add_argument("--image", default="lazar-library-loadtest:local")
            _ = one.add_argument("--processors", default="8" if name == "run" else "2")
            _ = one.add_argument("--memory", default="8g" if name == "run" else "4g")
            _ = one.add_argument("--server-env-file")
            _ = one.add_argument("--keep", action="store_true")
            _ = one.add_argument("--lose-one", action="store_true")
    report = commands.add_parser("report", allow_abbrev=False)
    _ = report.add_argument("results", nargs="+")
    _ = report.add_argument("--out", required=True)
    _ = report.add_argument("--diagnostic", action="store_true")
    return parser.parse_args(command)


def _commit() -> str:
    def git(*arguments: str) -> str:
        done = subprocess.run(  # noqa: S603  # Git, with fixed arguments.
            [GIT, *arguments], cwd=ROOT, stdout=subprocess.PIPE, text=True, check=True
        )
        return done.stdout.strip()

    commit = git("rev-parse", "HEAD")
    return commit + (" with changes not committed" if git("status", "--porcelain") else "")


def run(target: Target, options: RunOptions, *, command: str, disposable: str | None) -> Results:
    """Every part asked for, saved after each, so a run that stops keeps what it measured. Only a
    run that reaches its end is marked complete. A server the run did not start must carry the
    `disposable` mark, checked before anything is written to it."""
    if disposable is not None:
        # Before any write, and before any token goes to the address.
        scenarios.disposable(target, disposable)
        scenarios.bound(target)
    described = target.describe()
    facts = inside(target, "facts")[0]
    host = facts.pop("host", None)
    platform = str(host) if host is not None and disposable is not None else described.platform
    same_computer = {"docker": True, "railway": False}.get(platform)
    results = Results(
        facts=Facts(
            version=str(facts.pop("version")),
            driver_commit=_commit(),
            date=datetime.now(UTC).date().isoformat(),
            command=command,
            platform=platform,
            image=described.image,
            image_id=described.image_id,
            server=facts,
            processors_given=described.processors_given,
            memory_given=described.memory_given,
            client=client_facts(),
            same_computer=same_computer,
            cost_usd=options.cost_usd,
        ),
        strict=options.strict,
        durability_asked=options.durability,
    )

    def keep() -> None:
        _ = options.out.write_text(results.model_dump_json(indent=2))

    owned: list[str] = []
    tokens = scenarios.tokens(
        target,
        max(*options.callers, options.durability_callers),
        run_id=secrets.token_hex(6),
        owned=owned,
    )
    seeded = 0
    a_after = durability_a_after(options.notes)
    for notes in sorted(options.notes):
        print(f"{notes} notes", flush=True)
        seeded = scenarios.seed(target, want=notes).seeded
        scenarios.ready(target, tokens[0], mode=options.mode)
        for pace in options.pace:
            for callers in sorted(options.callers):
                results.loads.append(
                    scenarios.load(
                        target,
                        tokens,
                        seeded=seeded,
                        callers=callers,
                        pace=pace,
                        seconds=options.seconds,
                        mode=options.mode,
                        owned=owned,
                    )
                )
                keep()
        if options.durability and notes == a_after:
            try:
                results.durability_a = scenarios.durability_a(
                    target,
                    tokens,
                    seeded=seeded,
                    callers=options.durability_callers,
                    seconds=options.durability_seconds,
                    kill_at=options.kill_at,
                    lose_one=options.lose_one,
                    owned=owned,
                )
            except scenarios.NotKilled as error:
                results.unmeasured.append(f"durability A: {error}")
            keep()
    # B goes last: the server it brings back on a new disk holds no tokens until someone makes them.
    if options.durability and target.can_lose_disk():
        try:
            results.durability_b = scenarios.durability_b(
                target,
                tokens,
                seeded=seeded,
                callers=options.durability_callers,
                seconds=options.durability_seconds,
                kill_at=options.kill_at,
                disposable=disposable,
            )
        except scenarios.NotKilled as error:
            results.unmeasured.append(f"durability B: {error}")
    results.complete = True
    keep()
    return results


def durability_a_after(notes: Sequence[int]) -> int:
    """The size A runs at: the target's, when the run has it, so A counts toward the target even
    when larger sizes follow; else the largest."""
    return TARGET_NOTES if TARGET_NOTES in notes else max(notes)


def _judged(results: Results, out: Path) -> int:
    problems = broken(results)
    for problem in problems:
        print(f"NOT PUBLISHABLE: {problem}", flush=True)
    print(f"Results in {out}", flush=True)
    return 1 if problems else 0


def _docker(given: dict[str, object], *, options: RunOptions, command: str) -> int:
    docker = DockerOptions.model_validate(given, strict=False)
    target = DockerTarget(
        docker.image,
        Shape(processors=docker.processors, memory=docker.memory),
        env_file=docker.server_env_file,
    )
    try:
        target.start()
        results = run(target, options, command=command, disposable=None)
    finally:
        left = [] if docker.keep else target.remove()
        if docker.keep:
            print(f"Kept: containers, volumes and a network named {target.name}-*", flush=True)
        for name in left:
            print(f"LEFT BEHIND: {name}", flush=True)
    return 2 if left else _judged(results, options.out)


def _remote(given: dict[str, object], *, options: RunOptions, command: str) -> int:
    remote = RemoteOptions.model_validate(given, strict=False)
    target = RemoteTarget(
        str(remote.url).rstrip("/"),
        exec_command=remote.exec_command,
        image=remote.image,
        kill_command=remote.kill_command,
        restart_command=remote.restart_command,
        new_disk_command=remote.new_disk_command,
        held_off_command=remote.held_off_command,
    )
    results = run(target, options, command=command, disposable=remote.disposable_id)
    return _judged(results, options.out)


def main(command: list[str]) -> int:
    arguments = parse_arguments(command)
    if arguments.command == "report":
        loaded = [Results.model_validate_json(Path(one).read_text()) for one in arguments.results]
        try:
            written = page(loaded, diagnostic=arguments.diagnostic)
        except ValueError as refused:
            print(f"{refused}. Pass --diagnostic to write it as a diagnostic.", file=sys.stderr)
            return 1
        _ = Path(arguments.out).write_text(written)
        return 0
    given = {name: value for name, value in vars(arguments).items() if name != "command"}
    shared = {name: given.pop(name) for name in list(RunOptions.model_fields) if name in given}
    options = RunOptions.model_validate(shared, strict=False)
    # A run that stops early must not leave an older run's results looking like its own.
    options.out.unlink(missing_ok=True)
    start = _remote if arguments.command == "remote" else _docker
    return start(given, options=options, command=shown(command))


HIDDEN = {
    "--url": "<url>",
    "--exec": "<exec command>",
    "--kill-command": "<kill command>",
    "--restart-command": "<restart command>",
    "--new-disk-command": "<new disk command>",
    "--held-off-command": "<held off command>",
    "--disposable-id": "<disposable id>",
    "--out": None,
    "--server-env-file": None,
}
"""What the page shows in place of each value: a placeholder, or None for a file's name alone.
The page names the command, never an address, a host's commands or a folder that ran it."""


def shown(command: list[str]) -> str:
    """The command as the page shows it, its values for `HIDDEN` options replaced."""
    parts: list[str] = []
    hide: str | None = None
    for part in command:
        flag, equals, value = part.partition("=")
        if hide is not None:
            parts.append(_hidden(hide, part))
            hide = None
        elif part in HIDDEN:
            parts.append(part)
            hide = part
        elif equals and flag in HIDDEN:
            parts.append(f"{flag}={_hidden(flag, value)}")
        else:
            parts.append(part)
    return "python -m tools.loadtest " + shlex.join(parts)


def _hidden(flag: str, value: str) -> str:
    placeholder = HIDDEN[flag]
    return Path(value).name if placeholder is None else placeholder


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
