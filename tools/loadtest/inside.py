"""The part of the load test that runs beside the server, in its container.

The driver sends this file packed into one `python3 -c` argument, so it needs nothing but the
image's own Python and the library installed in it, and passes through `docker exec` or
`railway ssh` alike. Each command prints JSON lines:

- `seed FIRST COUNT`: saves invented notes FIRST to FIRST+COUNT-1 straight into the store.
- `count`: how many notes the store holds, and how many of them are seeded ones.
- `callers PREFIX COUNT`: gives COUNT new people a token each, and prints the tokens. A name
  already in use fails the command, so no one else's token is replaced.
- `sample SECONDS EVERY`: the container's processor, memory, disk and network counters. A counter
  it cannot read is null, never 0.
- `verify DIR PACKED`: reads the saves in PACKED as the library does and names those the store in
  DIR lacks. PACKED is `pack`ed JSON lines.
- `whole DIR`: whether SQLite finds the store in DIR whole, and the library opens it.
- `lose KEY`: deletes a note through the library, for a check that a loss is noticed.
- `facts`: the version, processors and memory the server has, and the host it runs on.
- `boot`: when the container's first process started, which changes only when it is replaced.
- `disk DIR [MARK]`: the mark this run left on the disk at DIR, after leaving MARK if given, so a
  restart can be told from a move to a new disk. A mark it cannot read fails the command.
- `bind KEY WORD`: saves a note under KEY with WORD as its title, through the library, for the
  driver to read over the server's address: found there, the address reaches this store.
- `origin`: the address the server's deployment gives it: Railway's own public domain, or else
  `LOADTEST_ORIGIN`, which whoever deployed a disposable server set on it.
- `tidy PACKED`: deletes, through the library, the notes under the keys in PACKED, those this run
  saved or tried to save, so the next load starts on the seeded notes alone. Any other note stays.
- `recover DIR MARK`: on a new disk, before anything is restored onto it: whether DIR holds no
  store and no mark but the disposable one, which must be MARK unless MARK is empty, and whether
  the server waits, nobody having a token and nothing serving or backing up. Only then restores
  the backup into DIR.
- `hold KEY SECONDS`: saves a note under KEY through the library and, before the save commits,
  holds the store's write open for SECONDS, so a kill can be sent while a real save holds. Prints
  when it holds, and when it committed.
- `disposable`: the mark someone left on a server's disk to say it holds nothing but test data.

The driver imports the same file for the notes, so both sides invent the same ones.
"""

import base64
import json
import os
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path

from pydantic import BaseModel

SEED = 20261231
STORE = "library.sqlite3"
KINDS = ("research", "feedback", "idea")
STATUSES = ("draft", "accepted", "accepted", "accepted", "superseded")
PROJECTS = tuple(f"team-{number:02d}" for number in range(12))
TAGS = tuple(f"topic-{number:02d}" for number in range(50))
SYLLABLES = tuple(
    first + vowel
    for first in ("b", "c", "d", "f", "g", "k", "l", "m", "n", "p", "r", "s", "t", "v", "z")
    for vowel in ("a", "e", "i", "o", "u", "ai", "ou")
)
VOCABULARY_SIZE = 5000
BATCH = 1000
"""Notes saved in one transaction while seeding."""


def _vocabulary() -> tuple[str, ...]:
    """Made-up words, the same on every computer. Real text is not needed, only its shape: a few
    words are everywhere and most are rare, which is what makes a word index work hard."""
    chosen = random.Random(SEED)  # noqa: S311  # Invented text, not a secret.
    words: list[str] = []
    seen: set[str] = set()
    while len(words) < VOCABULARY_SIZE:
        word = "".join(chosen.choice(SYLLABLES) for _ in range(chosen.randint(2, 4)))
        if word not in seen:
            seen.add(word)
            words.append(word)
    return tuple(words)


WORDS = _vocabulary()
_WEIGHTS = tuple(1 / (rank**1.07) for rank in range(1, VOCABULARY_SIZE + 1))
_CUMULATIVE = tuple(accumulate(_WEIGHTS))
SEARCHED = WORDS[40:2000]
"""Words a person would search for: neither the commonest nor the rarest."""


class Tidied(BaseModel):
    deleted: int


class Caller(BaseModel):
    removed_at: str | None


class Callers(BaseModel):
    """What `lazar-library access list` prints."""

    callers: list[Caller]


class Verified(BaseModel):
    """What `verify` found: every save it was given is counted in `checked`."""

    store_found: bool
    checked: int
    missing: list[str]


class Whole(BaseModel):
    store_found: bool
    integrity: str
    opens: bool


class Saved(BaseModel):
    """A save the server confirmed, as `verify` looks it up."""

    key: str
    version: int
    title: str


def pack_keys(keys: Sequence[str]) -> str:
    """Keys as one command-line argument, as `pack` does."""
    return base64.b64encode(zlib.compress("\n".join(keys).encode())).decode()


def unpack(packed: str) -> list[str]:
    return [
        line for line in zlib.decompress(base64.b64decode(packed)).decode().splitlines() if line
    ]


def pack(saves: list[Saved]) -> str:
    """Saves as one command-line argument: compressed, and in letters any shell passes on."""
    lines = "".join(save.model_dump_json() + "\n" for save in saves)
    return base64.b64encode(zlib.compress(lines.encode())).decode()


@dataclass(frozen=True)
class Note:
    key: str
    title: str
    text: str
    data: dict[str, str]
    tags: tuple[str, ...]

    def arguments(self) -> dict[str, object]:
        return {
            "collection": "note",
            "key": self.key,
            "title": self.title,
            "text": self.text,
            "data": self.data,
            "tags": list(self.tags),
        }


def seeded_key(number: int) -> str:
    """Known without making the note, so a reader can ask for any seeded note."""
    return f"{KINDS[number % len(KINDS)]}:load-{number:07d}"


def note(number: int, *, key: str | None = None) -> Note:
    """Seeded note `number`, or a new one under `key` with the same shape. Lengths are those of
    research notes: a title of a few words, and 80 to 400 words of text."""
    chosen = random.Random(SEED * 10_000_000 + number)  # noqa: S311  # Invented text.
    words = chosen.choices(WORDS, cum_weights=_CUMULATIVE, k=chosen.randint(84, 408))
    title = " ".join(words[:4]).capitalize()
    sentences = [
        " ".join(words[at : at + 12]).capitalize() + "." for at in range(4, len(words), 12)
    ]
    return Note(
        key=key or seeded_key(number),
        title=title,
        text=" ".join(sentences),
        data={
            "kind": (key or seeded_key(number)).partition(":")[0],
            "project": chosen.choice(PROJECTS),
            "status": chosen.choice(STATUSES),
        },
        tags=tuple(sorted(set(chosen.sample(TAGS, chosen.randint(0, 3))))),
    )


def _seed(first: int, count: int) -> None:
    from returns.result import Failure

    from lazar_library.library import Library
    from lazar_library.saving import put_record
    from lazar_library.store import write
    from lazar_library.store_records import RecordInput

    library = Library()
    # Built once: the property makes a new model each time it is read.
    collections = library.collections
    data_dir = Path(os.environ["LAZAR_LIBRARY_DATA_DIR"])
    began = time.monotonic()
    done = 0
    with library.session(data_dir) as session:
        for start in range(first, first + count, BATCH):
            with write(session):
                for number in range(start, min(start + BATCH, first + count)):
                    made = note(number)
                    saved = put_record(
                        session,
                        RecordInput.model_validate(made.arguments(), strict=False),
                        collections=collections,
                        request_key=f"seed-{number}",
                    )
                    if isinstance(saved, Failure):
                        raise SystemExit(f"note {number} was refused: {saved}")
            done = min(start + BATCH, first + count) - first
            print(
                json.dumps({"seeded": done, "seconds": round(time.monotonic() - began, 1)}),
                flush=True,
            )


def _callers(prefix: str, count: int) -> None:
    from lazar_library.library import Library
    from lazar_library.serving.callers import CallerKind, add
    from lazar_library.serving.server_file import beside

    library = Library()
    file = beside(Path(os.environ["LAZAR_LIBRARY_DATA_DIR"]), library.db_file)
    for number in range(count):
        name = f"{prefix}-{number:04d}"
        made = add(file, name, kind=CallerKind.PERSON, saved_before=False, new_token=False)
        print(json.dumps({"name": name, "token": made.unwrap()}), flush=True)


def _count() -> None:
    from sqlalchemy import func, select

    from lazar_library.library import Library
    from lazar_library.store_records_models import Record
    from lazar_library.workspaces import SHARED

    with Library().session(Path(os.environ["LAZAR_LIBRARY_DATA_DIR"])) as session:
        notes = (
            select(func.count())
            .select_from(Record)
            .where(Record.collection == "note", Record.deleted_at.is_(None))
        )
        found = session.scalar(notes)
        # Every note counts against the dataset, but only shared ones can be the seeded range the
        # callers read from.
        seeded = session.scalar(
            notes.where(Record.workspace == SHARED, Record.key.like("%:load-%"))
        )
    print(json.dumps({"notes": found, "seeded": seeded}), flush=True)


def _cpu(cgroup: Path) -> dict[str, float | None]:
    used = [
        int(value)
        for name, _, value in (
            line.partition(" ") for line in _text(cgroup / "cpu.stat").splitlines()
        )
        if name == "usage_usec"
    ]
    return {"cpu_usec": used[0] if used else None}


def _disk(cgroup: Path) -> dict[str, float | None]:
    try:
        # Empty until the container first reads or writes, which is 0 and not unknown.
        io = (cgroup / "io.stat").read_text()
    except OSError:
        return {"disk_read_bytes": None, "disk_written_bytes": None}
    fields = [field.partition("=") for line in io.splitlines() for field in line.split()[1:]]
    return {
        "disk_read_bytes": sum(int(value) for name, _, value in fields if name == "rbytes"),
        "disk_written_bytes": sum(int(value) for name, _, value in fields if name == "wbytes"),
    }


def _network() -> dict[str, float | None]:
    devices = [
        numbers.split()
        for name, _, numbers in (
            line.partition(":") for line in _text(Path("/proc/net/dev")).splitlines()[2:]
        )
        if name.strip() != "lo"
    ]
    if not devices:
        return {"net_received_bytes": None, "net_sent_bytes": None}
    return {
        "net_received_bytes": sum(int(numbers[0]) for numbers in devices),
        "net_sent_bytes": sum(int(numbers[8]) for numbers in devices),
    }


def _counters() -> dict[str, float | None]:
    """The container's own counters, from cgroup v2 and its network namespace. One it cannot read
    is None."""
    cgroup = Path("/sys/fs/cgroup")
    memory = _text(cgroup / "memory.current")
    data = Path(os.environ.get("LAZAR_LIBRARY_DATA_DIR", "/data"))
    stat = os.statvfs(data)
    return {
        **_cpu(cgroup),
        "memory_current": int(memory) if memory.isdigit() else None,
        **_disk(cgroup),
        **_network(),
        "disk_used_bytes": (stat.f_blocks - stat.f_bfree) * stat.f_frsize,
        "store_bytes": sum(
            path.stat().st_size for path in data.glob("library.sqlite3*") if path.is_file()
        ),
    }


def _sample(seconds: float, every: float) -> None:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        print(json.dumps({"at": time.time(), **_counters()}), flush=True)
        time.sleep(every)


def _verify(data_dir: Path, packed: str) -> None:
    """A save counts as kept when the library reads the note, not deleted, at that version or
    later, and its version holds the title it was saved with."""
    from lazar_library.library import Library
    from lazar_library.store_records import get
    from lazar_library.workspaces import SHARED

    lines = zlib.decompress(base64.b64decode(packed)).decode().splitlines()
    saves = [Saved.model_validate_json(line) for line in lines if line.strip()]
    if not (data_dir / STORE).is_file():
        print(Verified(store_found=False, checked=0, missing=[]).model_dump_json())
        return
    missing: list[str] = []
    with Library().session(data_dir) as session:
        for save in saves:
            newest = get(session, "note", key=save.key, workspace=SHARED)
            that = get(session, "note", key=save.key, version=save.version, workspace=SHARED)
            newest_version = newest.get("version") if newest is not None else None
            if (
                not isinstance(newest_version, int)
                or newest_version < save.version
                or that is None
                or that.get("title") != save.title
            ):
                missing.append(save.key)
    print(Verified(store_found=True, checked=len(saves), missing=missing).model_dump_json())


def _whole(data_dir: Path) -> None:
    """`integrity_check` reads every page, so a torn file shows; then the library opens it."""
    store = data_dir / STORE
    if not store.is_file():
        print(Whole(store_found=False, integrity="no store", opens=False).model_dump_json())
        return
    rows = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    try:
        integrity = ", ".join(row[0] for row in rows.execute("PRAGMA integrity_check"))
    finally:
        rows.close()
    print(Whole(store_found=True, integrity=integrity, opens=_opens(data_dir)).model_dump_json())


def _opens(data_dir: Path) -> bool:
    """Whether the library itself takes the file, its tables and version included."""
    from sqlalchemy.exc import DBAPIError

    from lazar_library.library import Library
    from lazar_library.store_errors import StoreUnavailable

    try:
        with Library().session(data_dir):
            return True
    except (StoreUnavailable, DBAPIError):
        return False


def _lose(key: str) -> None:
    from returns.result import Failure

    from lazar_library.library import Library
    from lazar_library.store_records import delete
    from lazar_library.workspaces import SHARED

    with Library().session(Path(os.environ["LAZAR_LIBRARY_DATA_DIR"])) as session:
        done = delete(
            session, "note", key=key, request_key=f"loadtest-lose-{key}", workspace=SHARED
        )
    if isinstance(done, Failure):
        raise SystemExit(f"{key} was not deleted: {done.failure()}")
    print(json.dumps({"lost": key}), flush=True)


DISK_MARK = ".loadtest-disk"
DISPOSABLE_MARK = ".loadtest-disposable"


def _boot() -> None:
    """The first process's start, in clock ticks since the computer started, with the computer's
    own start, so a new container or a restarted one reads differently."""
    started = _text(Path("/proc/1/stat")).rpartition(")")[2].split()[19]
    booted = _text(Path("/proc/sys/kernel/random/boot_id"))
    print(json.dumps({"boot": f"{booted}:{started}"}), flush=True)


def _disk_mark(data_dir: Path, mark: str | None) -> None:
    """None only when the folder is there and holds no mark: a mark that cannot be read raises."""
    marked = data_dir / DISK_MARK
    if mark is not None:
        _ = marked.write_text(mark)
    if not data_dir.is_dir():
        raise SystemExit(f"{data_dir} is not a folder")
    print(json.dumps({"mark": marked.read_text() if marked.exists() else None}), flush=True)


def _save(key: str, title: str, *, hold: float = 0.0) -> None:
    """A note saved through the library, as the server saves one. With `hold`, the write stays
    open that long before it commits: other saves wait for the store's lock meanwhile."""
    from returns.result import Failure

    from lazar_library.library import Library
    from lazar_library.saving import put_record
    from lazar_library.store import write
    from lazar_library.store_records import RecordInput

    library = Library()
    made = note(0, key=key).arguments() | {"title": title}
    with library.session(Path(os.environ["LAZAR_LIBRARY_DATA_DIR"])) as session, write(session):
        saved = put_record(
            session,
            RecordInput.model_validate(made, strict=False),
            collections=library.collections,
            request_key=f"loadtest-{key}",
        )
        if isinstance(saved, Failure):
            raise SystemExit(f"{key} was refused: {saved.failure()}")
        if hold:
            print(json.dumps({"holding": key, "pid": os.getpid()}), flush=True)
            time.sleep(hold)
    print(json.dumps({"committed" if hold else "bound": key}), flush=True)


def _hold(key: str, seconds: float) -> None:
    """A save that holds its write for `seconds`, in a child in a session of its own that ignores
    hangups and terminations: whatever ends the session this program was started in, such as a
    remote command's cleanup, leaves the hold going until it commits. A SIGKILL still stops it,
    as the server's end does. This program waits for it and ends as it does."""
    child = os.fork()
    if child:
        _, status = os.waitpid(child, 0)
        raise SystemExit(os.waitstatus_to_exitcode(status))
    os.setsid()
    for ending in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        _ = signal.signal(ending, signal.SIG_IGN)
    _save(key, "held", hold=seconds)


def _tidy(keys: list[str]) -> None:
    from returns.result import Failure

    from lazar_library.library import Library
    from lazar_library.store_records import delete, get
    from lazar_library.workspaces import SHARED

    deleted = 0
    with Library().session(Path(os.environ["LAZAR_LIBRARY_DATA_DIR"])) as session:
        for key in keys:
            found = get(session, "note", key=key, workspace=SHARED)
            if found is None:
                continue
            # A later run may save the same key again; its version keeps the request its own.
            request = f"loadtest-tidy-{key}-{found['version']}"
            done = delete(session, "note", key=key, request_key=request, workspace=SHARED)
            if isinstance(done, Failure):
                raise SystemExit(f"{key} was not deleted: {done.failure()}")
            deleted += 1
    print(Tidied(deleted=deleted).model_dump_json(), flush=True)


SERVER_FILES = frozenset({
    "lost+found", "library.server.sqlite3", "library.server.sqlite3-wal",
    "library.server.sqlite3-shm", "library.server.sqlite3-journal", "library.server.fetch.lock",
})  # fmt: skip
"""What a server waiting for its first token makes on a new disk: who may call, and nothing of
the store."""


def _recover(data_dir: Path, mark: str) -> None:
    """Restores the backup only onto a disk that holds no store, carries `mark` when one is given,
    and whose server is waiting: nobody has a token, and nothing serves or backs up."""
    found = sorted(entry.name for entry in data_dir.iterdir())
    fresh = set(found) <= SERVER_FILES | {DISPOSABLE_MARK}
    owned = not mark or _text(data_dir / DISPOSABLE_MARK) == mark
    # Asking who may call opens the server's own store, so a disk not taken is left as it was.
    standby = fresh and owned and not _anyone_may_call() and not _library_running()
    restored = fresh and owned and standby and _restore() and (data_dir / STORE).is_file()
    print(
        json.dumps({
            "fresh": fresh, "owned": owned, "standby": standby, "found": found[:20],
            "restored": restored,
        }),
        flush=True,
    )  # fmt: skip


def _library_command() -> str:
    command = shutil.which("lazar-library")
    if command is None:
        raise SystemExit("the library's command is not installed here")
    return command


def _anyone_may_call() -> bool:
    listed = subprocess.run(  # noqa: S603  # The library's own command, with fixed arguments.
        [_library_command(), "access", "list"], stdout=subprocess.PIPE, check=True
    )
    known = Callers.model_validate_json(listed.stdout)
    return any(caller.removed_at is None for caller in known.callers)


def _library_running() -> bool:
    """Whether a program of the library serves or backs up here, from every process's arguments."""
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            arguments = cmdline.read_bytes().split(b"\0")
        except OSError:
            continue
        if b"serve" in arguments or (b"backup" in arguments and b"run" in arguments):
            return True
    return False


def _restore() -> bool:
    done = subprocess.run(  # noqa: S603  # The library's own command, with fixed arguments.
        [_library_command(), "backup", "restore"],
        stdout=subprocess.DEVNULL,
        stderr=sys.stderr,
        check=False,
    )
    return done.returncode == 0


def _disposable() -> None:
    data = Path(os.environ.get("LAZAR_LIBRARY_DATA_DIR", "/data"))
    print(json.dumps({"mark": _text(data / DISPOSABLE_MARK) or None}), flush=True)


def _facts() -> None:
    from importlib.metadata import version

    cgroup = Path("/sys/fs/cgroup")
    quota, _, period = _text(cgroup / "cpu.max").partition(" ")
    memory = _text(cgroup / "memory.max")
    model = next(
        (
            line.partition(":")[2].strip()
            for line in _text(Path("/proc/cpuinfo")).splitlines()
            if line.startswith("model name")
        ),
        "unknown",
    )
    print(
        json.dumps(
            {
                "version": version("lazar-library"),
                "processors_seen": os.cpu_count(),
                "processor_limit": None if quota in ("", "max") else int(quota) / int(period),
                "memory_limit_bytes": int(memory) if memory.isdigit() else None,
                "processor_model": model,
                "host": "railway" if "RAILWAY_PROJECT_ID" in _environment() else None,
            }
        ),
        flush=True,
    )


def _environment() -> set[str]:
    """Names of the server's own settings, from its first process: a remote shell may not carry
    them. Only names, never values."""
    names = {
        entry.partition(b"=")[0].decode(errors="replace")
        for entry in _bytes(Path("/proc/1/environ")).split(b"\0")
    }
    return names | set(os.environ)


def _bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _text(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def main(arguments: list[str]) -> int:
    match arguments:
        case ["seed", first, count]:
            _seed(int(first), int(count))
        case ["count"]:
            _count()
        case ["callers", prefix, count]:
            _callers(prefix, int(count))
        case ["sample", seconds, every]:
            _sample(float(seconds), float(every))
        case ["verify", data_dir, packed]:
            _verify(Path(data_dir), packed)
        case ["whole", data_dir]:
            _whole(Path(data_dir))
        case ["lose", key]:
            _lose(key)
        case ["boot"]:
            _boot()
        case ["disk", data_dir]:
            _disk_mark(Path(data_dir), None)
        case ["disk", data_dir, mark]:
            _disk_mark(Path(data_dir), mark)
        case ["bind", key, word]:
            _save(key, word)
        case ["hold", key, seconds]:
            _hold(key, float(seconds))
        case ["origin"]:
            given = os.environ.get("RAILWAY_PUBLIC_DOMAIN") or os.environ.get("LOADTEST_ORIGIN")
            print(json.dumps({"origin": given or None}), flush=True)
        case ["tidy", packed]:
            _tidy(unpack(packed))
        case ["recover", data_dir, mark]:
            _recover(Path(data_dir), mark)
        case ["disposable"]:
            _disposable()
        case ["facts"]:
            _facts()
        case _:
            print(__doc__, file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
