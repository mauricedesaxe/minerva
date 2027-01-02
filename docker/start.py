#!/usr/bin/env python3
"""The container's main program: the server, and the backup beside it.

Both run in one container because some hosts, such as Railway, attach a disk to one service only.
Options are passed on to `minerva serve`.
"""

import logging
import os
import signal
import subprocess
import sys
import time

from pydantic import BaseModel, ValidationError

_LOG = logging.getLogger("minerva-server")
COMMAND = "minerva"
TICK_SECONDS = 0.2
ASK_AGAIN_SECONDS = 2.0
BACKUP_AGAIN_SECONDS = 10.0
WAIT_FOR_BACKUP = "wait-for-backup"
ASK_BACKUP_SECONDS = 10
"""One question alone takes 4 s on half a processor."""
STOP_SECONDS = 50.0
"""For the server and then the backup, together. The guide has Docker and Railway wait 60 s before
they kill the container, and a warning that comes later than that is never written."""
KEPT_FOR_BACKUP_SECONDS = 30.0
"""The server needs up to 15 s of the rest: 10 for open requests, and 5 for its own threads."""


class _Caller(BaseModel):
    removed_at: str | None


class _Callers(BaseModel):
    callers: list[_Caller]


class Stop:
    """Whether the container was told to stop. A flag that is polled, because a signal handler must
    not take a lock that the program it interrupted may hold."""

    def __init__(self) -> None:
        self.asked: bool = False
        for number in (signal.SIGTERM, signal.SIGINT):
            _ = signal.signal(number, self._ask)

    def _ask(self, *_: object) -> None:
        self.asked = True

    def wait(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while not self.asked and time.monotonic() < until:
            time.sleep(TICK_SECONDS)


def _oauth_password_configured() -> bool:
    has_password = bool(os.environ.get("MINERVA_OAUTH_PASSWORD", "").strip())
    has_url = bool(
        (
            os.environ.get("MINERVA_PUBLIC_URL") or os.environ.get("RAILWAY_PUBLIC_DOMAIN") or ""
        ).strip()
    )
    return has_password and has_url


def _someone_may_call() -> bool:
    if _oauth_password_configured():
        return True
    asked = subprocess.run(  # noqa: S603  # The command beside this one, with fixed arguments.
        [COMMAND, "access", "list"], stdout=subprocess.PIPE, check=True
    )
    known = _Callers.model_validate_json(asked.stdout)
    return any(caller.removed_at is None for caller in known.callers)


def _wait_for_someone(stop: Stop) -> None:
    """The backup waits as well. On a new disk it would point the bucket at an empty store, and a
    restore would then find that one."""
    if stop.asked or _someone_may_call():
        return
    _LOG.warning(
        "Nobody has a token yet, so nothing is served or backed up. To bring back a lost library, "
        + "run `minerva backup restore` in this container first. Then add someone with "
        + "`minerva access add NAME`. The server starts by itself."
    )
    while not stop.asked:
        stop.wait(ASK_AGAIN_SECONDS)
        if _someone_may_call():
            return


class Backup:
    """Started again whenever it ends, so storage that does not answer never stops the server."""

    def __init__(self) -> None:
        self.running: subprocess.Popen[bytes] | None = None
        self.not_before: float = 0.0
        self.wanted: bool = bool(os.environ.get("S3_BUCKET", "").strip())
        if not self.wanted:
            _LOG.warning("S3_BUCKET is not set, so nothing copies these notes anywhere else.")

    def keep_running(self) -> None:
        if not self.wanted or time.monotonic() < self.not_before:
            return
        if self.running is None or self.running.poll() is not None:
            self.not_before = time.monotonic() + BACKUP_AGAIN_SECONDS
            self.running = subprocess.Popen([COMMAND, "backup", "run"])  # noqa: S603  # Fixed arguments.

    def end(self, *, until: float) -> bool:
        """Whether it was uploading when it was told to upload the rest and end. It is asked first,
        because Litestream exits with 0 even when its last upload fails."""
        if not self.wanted:
            return True
        if self.running is not None and self.running.poll() is None:
            uploading = _uploading(until=until)
            if _end(self.running, until=until) == 0 and uploading:
                return True
        _LOG.warning(
            "The backup was not uploading when it ended. The newest saves may be on this disk "
            + "only, so keep it."
        )
        return False


def _uploading(*, until: float) -> bool:
    seconds = max(0.0, min(ASK_BACKUP_SECONDS, until - time.monotonic()))
    asked = subprocess.run(  # noqa: S603  # The command beside this one, with fixed arguments.
        [WAIT_FOR_BACKUP, f"{seconds:.0f}"], stdout=subprocess.DEVNULL, check=False
    )
    return asked.returncode == 0


def _end(program: subprocess.Popen[bytes], *, until: float) -> int | None:
    """Its exit code, or None when it had to be killed because its time was up."""
    if program.poll() is None:
        program.terminate()
    try:
        return program.wait(timeout=max(0.0, until - time.monotonic()))
    except subprocess.TimeoutExpired:
        program.kill()
        _ = program.wait()
        return None


def main(options: list[str]) -> int:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    stop = Stop()
    try:
        _wait_for_someone(stop)
    except (subprocess.CalledProcessError, ValidationError) as error:
        _LOG.warning("Cannot tell who may call: %s", error)
        return 1
    if stop.asked:
        return 0
    port_args: list[str] = []
    port = os.environ.get("PORT", "").strip()
    if port and "--port" not in options and not any(opt.startswith("--port=") for opt in options):
        port_args = ["--port", port]
    server = subprocess.Popen(  # noqa: S603  # The options are the container's own command.
        [COMMAND, "serve", "--host", "0.0.0.0", *port_args, *options]  # noqa: S104  # Docker decides who reaches it.
    )
    backup = Backup()
    while server.poll() is None and not stop.asked:
        backup.keep_running()
        time.sleep(TICK_SECONDS)
    # The backup last: it uploads what is left when it is told to stop, and until the server has
    # ended there can still be another save.
    until = time.monotonic() + STOP_SECONDS
    code = _end(server, until=until - KEPT_FOR_BACKUP_SECONDS)
    if code is None:
        _LOG.warning("The server did not end in time, so it was killed.")
    uploaded = backup.end(until=until)
    if stop.asked:
        return 0 if uploaded and code is not None else 1
    return code or 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
