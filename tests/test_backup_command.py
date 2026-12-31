"""The backup plan: `lazar-library backup` takes any provider from the environment, replicates in the
foreground where a service manager runs it, and never repeats a key."""

import os
import re
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

from lazar_library.cli import main
from lazar_library.library import Library
from lazar_library.replica_domain import VERSION
from lazar_library.store import DB_FILE
from tests.backup_world import channels, gzipped, seed_channels, store_bytes
from tests.host import READER

SIGNING = "made-up-signing-key"
LIBRARY = Library(schema=READER)
REPOSITORY = Path(__file__).parents[1]


class StorageServer(ThreadingHTTPServer):
    """Just enough S3 for the pointer object: put a key, get a key, or answer that it is missing."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _StorageHandler)
        self.objects: dict[str, bytes] = {}

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _StorageHandler(BaseHTTPRequestHandler):
    protocol_version: str = "HTTP/1.1"

    @property
    def objects(self) -> dict[str, bytes]:
        assert isinstance(self.server, StorageServer)
        return self.server.objects

    def do_PUT(self) -> None:
        self.objects[self.path] = self.rfile.read(int(self.headers["Content-Length"]))
        self._answer(200, b"")

    def do_GET(self) -> None:
        missing = b"<Error><Code>NoSuchKey</Code></Error>"
        found = self.objects.get(self.path)
        self._answer(404 if found is None else 200, missing if found is None else found)

    def _answer(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        _ = self.wfile.write(body)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def storage() -> Iterator[StorageServer]:
    server = StorageServer()
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    thread.join()
    server.server_close()


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A backup folder under /tmp, as macOS allows a control socket's path only 103 bytes."""
    for name in list(os.environ):
        if name.startswith(("S3_", "AWS_", "LAZAR_LIBRARY_")):
            monkeypatch.delenv(name)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="ll-") as folder:
        for name, value in {
            "HOME": str(tmp_path),
            "LAZAR_LIBRARY_DATA_DIR": str(data_dir),
            "LAZAR_LIBRARY_BACKUP_DIR": f"{folder}/backup",
            "S3_REGION": "auto",
            "S3_BUCKET": "teahouse-backups",
            "S3_ACCESS_KEY_ID": "made-up-id",
            "S3_SECRET_ACCESS_KEY": SIGNING,
        }.items():
            monkeypatch.setenv(name, value)
        # Also keeps a test on a Mac away from its real launchd.
        monkeypatch.setattr(sys, "platform", "linux")
        yield Path(folder) / "backup"


_run = partial(main, library=LIBRARY)


def _stand_in(runtime: Path, script: str) -> None:
    runtime.mkdir()
    litestream = runtime / f"litestream-{VERSION}"
    _ = litestream.write_text(f"#!/bin/sh\n{script}\n")
    litestream.chmod(0o700)


@pytest.fixture
def running(
    runtime: Path, tmp_path: Path, *, storage: StorageServer, monkeypatch: pytest.MonkeyPatch
) -> Iterator[subprocess.Popen[str]]:
    """The foreground command in a process of its own, with a stand-in for the Litestream binary
    that says which process it is and what it was given."""
    monkeypatch.setenv("S3_ENDPOINT", storage.endpoint + "/storage/v1/s3/")
    seed_channels(tmp_path / "data", "C9")
    _stand_in(runtime, 'echo "$$ $AWS_IGNORE_CONFIGURED_ENDPOINT_URLS $*"\nexec sleep 60')
    program = (
        "from lazar_library.cli import main; from tests.test_backup_command import LIBRARY; "
        "main(['backup', 'run'], library=LIBRARY)"
    )
    process = subprocess.Popen(  # noqa: S603  # This interpreter and this file's own program.
        [sys.executable, "-c", program], cwd=REPOSITORY, stdout=subprocess.PIPE, text=True
    )
    yield process
    process.terminate()
    _ = process.communicate(timeout=30)


def test_the_foreground_command_becomes_litestream_on_a_path_the_bucket_names(
    running: subprocess.Popen[str], runtime: Path, *, storage: StorageServer, tmp_path: Path
) -> None:
    """A service manager's stop signal then reaches Litestream itself."""
    assert running.stdout is not None
    assert running.stdout.readline() == (
        f"{running.pid} true replicate -config {runtime}/litestream.yml -no-expand-env\n"
    )
    [(key, pointer)] = storage.objects.items()
    assert key == "/storage/v1/s3/teahouse-backups/lazar-library/CURRENT"
    assert '/storage/v1/s3"\n' in (runtime / "litestream.yml").read_text()
    path, named = pointer.decode().splitlines()
    assert re.fullmatch(r"lazar-library/replica-\d{8}T\d{6}Z", path)
    assert named == str(tmp_path / "data" / DB_FILE)


def test_a_running_litestream_keeps_a_restore_and_a_second_one_out_until_it_stops(
    running: subprocess.Popen[str], tmp_path: Path, *, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "data" / DB_FILE
    copy = str(gzipped(tmp_path, store_bytes(tmp_path, "copy", "C1")))
    assert running.stdout is not None
    _ = running.stdout.readline()

    assert _run(["backup", "restore", "--file", copy, "--replace"]) == 1
    assert _run(["backup", "run"]) == 1
    assert capsys.readouterr().err.count("Stop it, or wait for it to end") == 2
    assert channels(store) == ["C9"]

    running.terminate()
    _ = running.wait(timeout=30)
    assert _run(["backup", "restore", "--file", copy, "--replace"]) == 0
    assert channels(store) == ["C1"]


def test_a_restore_ignores_an_endpoint_from_the_users_own_aws_settings(
    runtime: Path, tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No S3_ENDPOINT means AWS. Litestream reads AWS_ENDPOINT_URL and ~/.aws/config unless told."""
    monkeypatch.setenv("AWS_ENDPOINT_URL", "https://another-tool.example.test")
    told = tmp_path / "told"
    _stand_in(runtime, f'echo "$AWS_IGNORE_CONFIGURED_ENDPOINT_URLS" > {told}; exit 1')
    path = "lazar-library/replica-20261021T080000Z"

    assert _run(["backup", "restore", "--path", path, "--target", str(tmp_path / "copy")]) == 1

    assert told.read_text() == "true\n"


def test_off_macos_the_background_job_is_refused_and_the_foreground_command_named(
    runtime: Path, tmp_path: Path, *, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_channels(tmp_path / "data", "C9")
    assert _run(["backup", "install"]) == 1
    assert capsys.readouterr().err == (
        "Error: the background job is for macOS only. Elsewhere, keep `backup run` running with "
        "your service manager, such as systemd.\n"
    )
    assert not runtime.exists()


def test_a_restore_needs_no_storage_for_a_file_on_this_computer(
    runtime: Path,
    tmp_path: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("S3_BUCKET")
    copy = gzipped(tmp_path, store_bytes(tmp_path, "copy", "C1"))
    target = tmp_path / "drill" / DB_FILE

    assert _run(["backup", "restore", "--file", str(copy), "--target", str(target)]) == 0

    assert channels(target) == ["C1"]
    assert f"Restored {copy} to {target}." in capsys.readouterr().out
    assert not runtime.exists()


def test_every_missing_storage_setting_is_named_at_once(
    runtime: Path,
    tmp_path: Path,
    *,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed_channels(tmp_path / "data", "C9")
    for name in ("S3_BUCKET", "S3_REGION", "S3_ACCESS_KEY_ID"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", " ")

    assert _run(["backup", "run"]) == 1

    assert capsys.readouterr().err == (
        "Error: storage settings are missing: set S3_BUCKET, S3_REGION, S3_ACCESS_KEY_ID, "
        "S3_SECRET_ACCESS_KEY.\n"
    )
    assert not (runtime / "litestream.yml").exists()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("S3_ENDPOINT", f"https://user:{SIGNING}@s3.example.test"),
        ("S3_ENDPOINT", f"https://s3.example.test/s3?{SIGNING}"),
        ("S3_ENDPOINT", f"https://s3.example.test/s3#{SIGNING}"),
        ("S3_ENDPOINT", "https://s3.example.test/teahouse-backups/"),
        ("S3_ENDPOINT", "https://tea.example.test/storage/v1/s3/teahouse-backups"),
        ("S3_ENDPOINT", SIGNING),
        ("S3_ACCESS_KEY_ID", f"{SIGNING}\nnext"),
        ("S3_SECRET_ACCESS_KEY", f"{SIGNING} next"),
        ("S3_BUCKET", f"{SIGNING}/folder"),
        ("S3_PATH_STYLE", SIGNING),
    ],
)
def test_a_malformed_setting_is_named_and_never_repeated(
    runtime: Path,
    name: str,
    *,
    value: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(name, value)

    assert _run(["backup", "status"]) == 1

    error = capsys.readouterr().err
    assert name in error
    assert SIGNING not in error
    assert error.count("\n") == 1
    assert _run(["list", "note"]) == 0
    assert not runtime.exists()


def test_a_wrong_data_folder_backs_up_no_empty_store(
    runtime: Path, tmp_path: Path, *, capsys: pytest.CaptureFixture[str]
) -> None:
    for operation in ("install", "run"):
        assert _run(["backup", operation]) == 1
        assert f"no store at {tmp_path / 'data' / DB_FILE}" in capsys.readouterr().err
    assert not runtime.exists()


def test_a_moment_without_a_time_zone_is_refused(
    runtime: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(["backup", "restore", "--at", "2026-01-31T09:00:00"]) == 1
    assert capsys.readouterr().err == "Error: at: Input should have timezone info\n"
    assert not runtime.exists()


def test_the_other_commands_never_load_the_s3_client() -> None:
    """Saving and searching stay quick, and need nothing of a backup."""
    program = "import lazar_library.cli, sys; print({'boto3', 'botocore'} & set(sys.modules))"
    done = subprocess.run(  # noqa: S603  # This interpreter and this file's own program.
        [sys.executable, "-c", program], cwd=REPOSITORY, capture_output=True, text=True, check=True
    )
    assert done.stdout == "set()\n"
