"""What Litestream's replica needs from the machine: the release download, the archive, the
binary's own commands and its control socket."""

import socket
import subprocess
import tarfile
from collections.abc import Sequence
from pathlib import Path

import requests
from returns.result import Failure, Result, Success

from lazar_library.environment import inherited_with
from lazar_library.replica_domain import NO_OTHER_ENDPOINT, DownloadFailed, Ran, ReplicaError


def download(url: str, target: Path) -> Result[None, str]:
    try:
        with requests.get(url, timeout=120, stream=True) as response, target.open("wb") as out:
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=1 << 20):
                _ = out.write(chunk)
    except (requests.RequestException, OSError) as error:
        target.unlink(missing_ok=True)
        return Failure(f"{type(error).__name__}: {error}")
    return Success(None)


def run_binary(argv: Sequence[str]) -> Ran:
    done = subprocess.run(  # noqa: S603  # Internal arguments.
        argv, capture_output=True, text=True, check=False, env=inherited_with(NO_OTHER_ENDPOINT)
    )
    return Ran(done.returncode, (done.stderr or done.stdout).strip())


def unpack_binary(archive: Path, target: Path) -> Result[Path, ReplicaError]:
    """Read the one member by name, so no path inside the archive decides where bytes land."""
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            member = bundle.extractfile("litestream")
            if member is None:
                return Failure(DownloadFailed(str(archive), "the litestream member is not a file"))
            with member, target.open("wb") as out:
                while chunk := member.read(1 << 20):
                    _ = out.write(chunk)
    except (tarfile.TarError, KeyError) as error:
        return Failure(DownloadFailed(str(archive), f"{type(error).__name__}: {error}"))
    return Success(target)


def get(path: Path, route: str) -> Result[bytes, str]:
    """One HTTP/1.0 GET over the control socket. The server closes the connection after the
    reply, so reading to EOF collects all of it."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(path))
            client.sendall(f"GET {route} HTTP/1.0\r\nHost: litestream\r\n\r\n".encode())
            chunks: list[bytes] = []
            while chunk := client.recv(65536):
                chunks.append(chunk)
    except OSError as error:
        return Failure(f"{type(error).__name__}: {error}")
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode(errors="replace")
    if status.split(" ")[1:2] != ["200"]:
        return Failure(f"control socket answered {status!r}")
    return Success(body)
