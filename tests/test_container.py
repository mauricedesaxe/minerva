"""The container's start program, its wait for the backup and its Git sign-in, as the image runs them.

The rules come from the company guide: nothing is served or backed up until someone has a token, an
ordinary stop uploads what is left or says that it did not, a backup that fails never stops the
server, and the Git token goes to one host only. The first three are about the order of events, so a
stand-in for the `minerva` command writes down what it was asked and when it ended. Like the
real backup, it ends with 0 even when nothing was uploaded.
"""

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import suppress
from itertools import product
from pathlib import Path
from typing import Literal, NamedTuple, Protocol

import pytest

DOCKER = Path(__file__).parents[1] / "docker"
# The image's own program, with shorter waits at a stop.
START = """import start
start.ASK_BACKUP_SECONDS, start.STOP_SECONDS, start.KEPT_FOR_BACKUP_SECONDS = 2, 8, 5
raise SystemExit(start.main([]))"""
STAND_IN = """#!/bin/sh
say() { echo "$1" >> "$EVENTS"; }
stay() { trap "sleep 0.3; say '$1 ended'; exit 0" TERM; while :; do sleep 0.05; done; }
case "$1 $2" in
    "access list") echo "{\\"callers\\": $(cat "$CALLERS")}" ;;
    "backup run")
        say 'backup began'
        [ "$BACKUP" = fails ] && exit 1
        [ "$BACKUP" = "fails once" ] && [ "$(grep -c 'backup began' "$EVENTS")" = 1 ] && exit 1
        [ "$BACKUP" = "storage silent" ] && trap '' TERM && exec sleep 30
        stay backup ;;
    "backup status")
        say 'backup asked'
        [ "$BACKUP" = "storage gone" ] && exit 1
        [ "$BACKUP" = "storage silent" ] && exec sleep 30
        [ "$BACKUP" = "nothing uploaded" ] && echo 'Last upload: none yet.' && exit 0
        echo 'Last upload: 2026-12-31T09:00:00+00:00.' ;;
    "serve "*) say 'server began'; [ "$SERVER" = fails ] && { sleep 0.5; exit 3; }
        [ "$SERVER" = "never ends" ] && trap '' TERM && exec sleep 30
        stay server ;;
esac
"""
NOBODY = "[]"
ONLY_A_REMOVED_ONE = '[{"name": "ada", "removed_at": "2026-12-31T09:00:00+00:00"}]'
SOMEONE = '[{"name": "ada", "removed_at": null}]'
WAITING = "Nobody has a token yet"
NOT_UPLOADED = "The backup was not uploading when it ended"

type Works = Literal["works", "fails", "never ends"]
type Backs = Literal[
    "works",
    "fails",
    "fails once",
    "nothing uploaded",
    "storage gone",
    "storage silent",
]


class Run(NamedTuple):
    process: subprocess.Popen[bytes]
    callers: Path
    events: Path
    said: Path

    def happened(self) -> list[str]:
        return self.events.read_text().splitlines()

    def until(self, event: str, *, times: int = 1) -> None:
        deadline = time.monotonic() + 20
        while self.happened().count(event) < times:
            assert time.monotonic() < deadline, (event, self.happened())
            time.sleep(0.02)

    def until_it_waits(self) -> None:
        deadline = time.monotonic() + 10
        while WAITING not in self.said.read_text():
            assert time.monotonic() < deadline, self.happened()
            time.sleep(0.02)

    def stop(self) -> int:
        self.process.send_signal(signal.SIGTERM)
        return self.process.wait(timeout=20)


class Start(Protocol):
    def __call__(
        self,
        *,
        callers: str,
        storage: bool = True,
        backup: Backs = "works",
        server: Works = "works",
    ) -> Run: ...


@pytest.fixture
def start(tmp_path: Path) -> Iterator[Start]:
    """Ends what a failed test left running, stand-ins included."""
    started: list[Run] = []

    def begin(
        *, callers: str, storage: bool = True, backup: Backs = "works", server: Works = "works"
    ) -> Run:
        run = _start(tmp_path, callers=callers, storage=storage, backup=backup, server=server)
        started.append(run)
        return run

    yield begin
    for run in started:
        with suppress(ProcessLookupError):
            os.killpg(run.process.pid, signal.SIGKILL)
        _ = run.process.wait()


def _start(folder: Path, *, callers: str, storage: bool, backup: Backs, server: Works) -> Run:
    command = folder / "minerva"
    _ = command.write_text(STAND_IN)
    command.chmod(0o755)
    (folder / "wait-for-backup").symlink_to(DOCKER / "wait-for-backup.py")
    known, events = folder / "callers", folder / "events"
    _ = known.write_text(callers)
    events.touch()
    said = folder / "said"
    with said.open("w") as stderr:
        process = subprocess.Popen(  # noqa: S603  # The image's own program, a stand-in command.
            [sys.executable, "-c", START],
            env={
                "PATH": f"{folder}:{os.environ['PATH']}",
                "PYTHONPATH": str(DOCKER),
                "PYTHONDONTWRITEBYTECODE": "1",
                "EVENTS": str(events),
                "CALLERS": str(known),
                "BACKUP": backup,
                "SERVER": server,
                "S3_BUCKET": "tea" if storage else "",
            },
            stderr=stderr,
            start_new_session=True,
        )
    return Run(process, known, events, said)


@pytest.mark.parametrize(
    ("callers", "storage"), product((NOBODY, ONLY_A_REMOVED_ONE), (True, False))
)
def test_nothing_starts_until_someone_has_a_token(
    start: Start, *, callers: str, storage: bool
) -> None:
    run = start(callers=callers, storage=storage)
    run.until_it_waits()
    assert run.happened() == []
    _ = run.callers.write_text(SOMEONE)
    run.until("server began")
    assert run.stop() == 0


@pytest.mark.parametrize("callers", (NOBODY, ONLY_A_REMOVED_ONE))
def test_a_stop_while_it_waits_ends_it_with_nothing_started(start: Start, callers: str) -> None:
    run = start(callers=callers, storage=True)
    run.until_it_waits()
    assert run.stop() == 0
    assert run.happened() == []


def test_oauth_password_starts_without_a_token_and_passes_railway_port(tmp_path: Path) -> None:
    command = tmp_path / "minerva"
    args_file = tmp_path / "serve-args"
    _ = command.write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        '  "access list") echo \'{"callers": []}\' ;;\n'
        '  "serve "*) echo "$@" > "$ARGS_FILE"; trap "exit 0" TERM; while :; do sleep 0.05; done ;;\n'
        "esac\n"
    )
    command.chmod(0o755)
    process = subprocess.Popen(  # noqa: S603  # The image's own program, a stand-in command.
        [sys.executable, "-c", START],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PYTHONPATH": str(DOCKER),
            "PYTHONDONTWRITEBYTECODE": "1",
            "ARGS_FILE": str(args_file),
            "MINERVA_OAUTH_PASSWORD": "test-password",
            "RAILWAY_PUBLIC_DOMAIN": "minerva.up.railway.app",
            "PORT": "9123",
        },
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not args_file.is_file():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert "--port 9123" in args_file.read_text()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        _ = process.wait()


def _railway_template_environment() -> dict[str, str]:
    template = json.loads((DOCKER.parent / "railway-template.json").read_text())
    [service] = template["services"]
    assert service["source"] == {"repo": "mauricedesaxe/minerva", "branch": "main"}
    assert service["volumeMounts"] == [{"mountPath": "/data"}]
    resolved: dict[str, str] = {}
    for key, spec in service["variables"].items():
        default = str(spec["defaultValue"])
        resolved[key] = "s" * 32 if default == "${{secret(32)}}" else default
    return resolved


def test_railway_template_defaults_validate_and_start_server_without_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from returns.pipeline import is_successful

    from minerva.environment import read_backup_settings, read_oauth_settings, read_settings

    template_env = _railway_template_environment()
    for key, value in template_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MINERVA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "minerva-template.up.railway.app")

    settings = read_settings()
    backup_settings = read_backup_settings()
    oauth_settings = read_oauth_settings()
    assert is_successful(settings)
    assert settings.unwrap().namespace is None
    assert is_successful(backup_settings)
    assert backup_settings.unwrap().bucket is None
    assert is_successful(oauth_settings)
    assert oauth_settings.unwrap().password_signin_enabled is True
    assert oauth_settings.unwrap().effective_public_url == "https://minerva-template.up.railway.app"
    assert oauth_settings.unwrap().owner == "owner"

    command = tmp_path / "minerva"
    events_file = tmp_path / "template-events"
    _ = command.write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        '  "access list") echo \'{"callers": []}\' ;;\n'
        '  "backup run") echo "backup:$*" >> "$EVENTS_FILE"; exit 0 ;;\n'
        '  "serve "*) echo "$@" >> "$EVENTS_FILE"; trap "exit 0" TERM; while :; do sleep 0.05; done ;;\n'
        "esac\n"
    )
    command.chmod(0o755)
    process = subprocess.Popen(  # noqa: S603  # The image's own program, a stand-in command.
        [sys.executable, "-c", START],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "PYTHONPATH": str(DOCKER),
            "PYTHONDONTWRITEBYTECODE": "1",
            "EVENTS_FILE": str(events_file),
            "RAILWAY_PUBLIC_DOMAIN": "minerva-template.up.railway.app",
            **template_env,
        },
        start_new_session=True,
    )
    try:
        for _ in range(500):
            if events_file.is_file():
                break
            time.sleep(0.02)
        assert events_file.read_text().splitlines() == ["serve --host 0.0.0.0 --port 8000"]
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    finally:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        _ = process.wait()


def test_the_backup_ends_after_the_server_when_the_container_stops(start: Start) -> None:
    run = start(callers=SOMEONE, storage=True)
    run.until("server began")
    run.until("backup began")
    assert run.stop() == 0
    assert run.happened()[-3:] == ["server ended", "backup asked", "backup ended"]
    assert NOT_UPLOADED not in run.said.read_text()


@pytest.mark.parametrize("backup", ("nothing uploaded", "storage gone"))
def test_a_stop_without_a_last_upload_says_so_and_does_not_end_with_0(
    start: Start, backup: Backs
) -> None:
    run = start(callers=SOMEONE, backup=backup)
    run.until("backup began")
    assert run.stop() == 1
    happened = run.happened()
    assert happened[-1] == "backup ended"
    assert set(happened[happened.index("server ended") + 1 : -1]) == {"backup asked"}
    assert NOT_UPLOADED in run.said.read_text()


def test_the_wait_for_the_backup_ends_in_time_when_one_question_never_does(tmp_path: Path) -> None:
    command = tmp_path / "minerva"
    _ = command.write_text("#!/bin/sh\nexec sleep 30\n")
    command.chmod(0o755)
    began = time.monotonic()
    done = subprocess.run(  # noqa: S603  # The image's own program, a stand-in command.
        [sys.executable, str(DOCKER / "wait-for-backup.py"), "1"],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert time.monotonic() - began < 5
    assert done.returncode == 1
    assert "not uploading, after 1 seconds" in done.stderr


@pytest.mark.parametrize("server", ("works", "never ends"))
def test_silent_storage_is_reported_before_the_container_would_be_killed(
    start: Start, server: Works
) -> None:
    run = start(callers=SOMEONE, server=server, backup="storage silent")
    run.until("server began")
    run.until("backup began")
    began = time.monotonic()
    assert run.stop() == 1
    # The one budget for both, 8 s here, with some room for a busy computer.
    assert time.monotonic() - began < 11
    assert NOT_UPLOADED in run.said.read_text()


def test_a_server_that_never_ends_still_leaves_the_backup_its_time(start: Start) -> None:
    run = start(callers=SOMEONE, server="never ends")
    run.until("server began")
    run.until("backup began")
    assert run.stop() == 1
    assert run.happened()[-2:] == ["backup asked", "backup ended"]
    assert NOT_UPLOADED not in run.said.read_text()


def test_a_stop_between_two_tries_of_the_backup_says_that_nothing_was_uploaded(
    start: Start,
) -> None:
    run = start(callers=SOMEONE, backup="fails")
    run.until("server began")
    run.until("backup began")
    assert run.stop() == 1
    assert run.happened()[-1] == "server ended"
    assert NOT_UPLOADED in run.said.read_text()


def test_a_backup_that_failed_starts_again_and_uploads_the_rest_at_the_stop(start: Start) -> None:
    run = start(callers=SOMEONE, backup="fails once")
    run.until("backup began", times=2)
    assert run.stop() == 0
    assert run.happened()[-3:] == ["server ended", "backup asked", "backup ended"]
    assert run.happened().count("server began") == 1


@pytest.mark.parametrize("backup", ("works", "storage gone"))
def test_a_server_that_fails_ends_the_container_with_its_code_after_the_backup(
    start: Start, backup: Backs
) -> None:
    run = start(callers=SOMEONE, server="fails", backup=backup)
    assert run.process.wait(timeout=20) == 3
    assert run.happened()[-1] == "backup ended"
    assert (NOT_UPLOADED in run.said.read_text()) == (backup == "storage gone")


@pytest.mark.parametrize("storage", (True, False))
def test_a_backup_that_fails_or_is_not_set_up_leaves_the_server_running(
    start: Start, *, storage: bool
) -> None:
    run = start(callers=SOMEONE, storage=storage, backup="fails")
    run.until("server began")
    if storage:
        run.until("backup began")
    # Long enough for the start program to have seen the failed backup.
    with pytest.raises(subprocess.TimeoutExpired):
        _ = run.process.wait(timeout=1)
    assert run.stop() == (1 if storage else 0)
    assert run.happened()[-1] == "server ended"
    assert ("backup began" in run.happened()) == storage


HOSTS = (
    "github.com",
    "gitlab.com",
    "github.com.example.com",
    "sub.github.com",
    "github.com:8443",
    "",
)


@pytest.mark.parametrize("declared", (None, "gitlab.com"))
def test_the_git_token_goes_to_the_declared_host_over_https_only(declared: str | None) -> None:
    answered: set[tuple[str, str, str]] = set()
    for action, protocol, host in product(
        ("get", "store", "erase"), ("https", "http", "ssh", ""), HOSTS
    ):
        done = subprocess.run(  # noqa: S603  # The image's own program.
            ["/bin/sh", str(DOCKER / "git-credential.sh"), action],
            input=f"protocol={protocol}\nhost={host}\n\n",
            env={"LAZAR_LIBRARY_GIT_TOKEN": "tea-token"}
            | ({} if declared is None else {"LAZAR_LIBRARY_GIT_HOST": declared}),
            capture_output=True,
            text=True,
            check=True,
        )
        if "tea-token" in done.stdout + done.stderr:
            answered.add((action, protocol, host))
    assert answered == {("get", "https", declared or "github.com")}
