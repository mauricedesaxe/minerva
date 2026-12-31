"""The backup plan: a gzip copy of a store restores by its key in the bucket or by its file, only once
it proved whole, and an older copy is upgraded on the way."""

import gzip
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from lazar_library.store import DB_FILE
from tests.backup_world import (
    BUCKET,
    FIRST_PATH,
    Terminal,
    World,
    channels,
    dumped_rows,
    gzipped,
    make_world,
    seed_channels,
    store_bytes,
)
from tests.host import FIRST_CHANNEL, FIRST_VERSION, build, open_reader

DATED = "snapshots/teahouse-20261017T120000Z.sqlite3.gz"


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    yield from make_world(tmp_path)


def test_restores_a_gzip_copy_by_its_key(world: World, tmp_path: Path) -> None:
    run = Terminal(world)
    world.bucket.objects[DATED] = gzip.compress(store_bytes(tmp_path, "snapshot", "C1", "C2"))
    copy = tmp_path / "copy" / DB_FILE

    assert run("restore", key=DATED, target=copy) == 0, run.text
    assert run.said.output == f"Restored {DATED} to {copy}.\n"
    assert dumped_rows(copy) == dumped_rows(tmp_path / "snapshot" / DB_FILE)

    missing = tmp_path / "missing" / DB_FILE
    assert run("restore", key="snapshots/nope.gz", target=missing) == 1
    assert run.said.errors == ["Error: no object at snapshots/nope.gz."]
    assert list(missing.parent.iterdir()) == []


def test_a_gzip_copy_replaces_the_live_store_and_never_a_store_moved_aside(
    world: World, tmp_path: Path
) -> None:
    run = Terminal(world)
    world.bucket.objects[DATED] = gzip.compress(store_bytes(tmp_path, "snapshot", "C1"))
    live = world.deps.store
    seed_channels(live.parent, "C4")

    assert run("restore", key=DATED, replace=True) == 0, run.text

    aside = live.with_name(f"{DB_FILE}.before-restore-20261021T080000Z")
    assert run.said.output.endswith(f"Replicating to the new path {BUCKET}/{FIRST_PATH}.\n")
    assert [channels(live), channels(aside)] == [["C1"], ["C4"]]
    for suffix in ("-wal", "-shm"):
        assert not live.with_name(live.name + suffix).exists()
    assert run("restore", key=DATED, replace=True) == 1
    assert f"{aside.name} exists" in run.text
    assert channels(aside) == ["C4"]


def _altered(*statements: str) -> Callable[[Path], None]:
    def alter(path: Path) -> None:
        with closing(sqlite3.connect(path, autocommit=True)) as raw:
            for statement in statements:
                _ = raw.execute(statement)

    return alter


def _overwritten_page(path: Path) -> None:
    with path.open("r+b") as raw:
        _ = raw.seek(4096 * 2)
        _ = raw.write(b"\xff" * 4096)


def _garbage(path: Path) -> None:
    _ = path.write_bytes(b"not a database at all" * 1000)


DAMAGE: dict[str, tuple[Callable[[Path], None], str]] = {
    "not a database": (_garbage, "not a SQLite database"),
    "malformed pages": (_overwritten_page, "database disk image is malformed"),
    "index out of step with its table": (
        _altered(
            "PRAGMA writable_schema = ON",
            """
            UPDATE sqlite_schema SET sql = 'CREATE INDEX channels_by_title ON channels (followed_at)'
            WHERE name = 'channels_by_title'
            """,
            "PRAGMA writable_schema = RESET",
        ),
        "integrity_check failed: ",
    ),
    "dangling foreign key": (
        _altered("INSERT INTO record_tags (record_id, tag) VALUES (404, 'tea')"),
        "foreign_key_check found 1 dangling rows, first record_tags rowid 1 pointing at a "
        + "missing records row",
    ),
    "a newer program's store": (
        _altered("UPDATE alembic_version SET version_num = 'reader_0003'"),
        "Alembic revision reader_0003",
    ),
}


@pytest.mark.parametrize("case", DAMAGE)
def test_a_copy_that_does_not_prove_whole_is_refused_and_the_store_left_alone(
    world: World, tmp_path: Path, *, case: str
) -> None:
    damage, reason = DAMAGE[case]
    live_dir = world.deps.store.parent
    seed_channels(live_dir, "C9")
    before = {path.name: path.read_bytes() for path in live_dir.iterdir()}
    _ = store_bytes(tmp_path, "snapshot", "C1")
    snapshot = tmp_path / "snapshot" / DB_FILE
    damage(snapshot)
    download = gzipped(tmp_path, snapshot.read_bytes())
    run = Terminal(world)

    assert run("restore", file=download, replace=True) == 1

    assert run.said.errors[0].startswith(f"Error: refusing {download}: ")
    assert reason in run.text
    assert {path.name: path.read_bytes() for path in live_dir.iterdir()} == before


@pytest.mark.parametrize("cut", ["not gzip at all", "cut short", "missing"])
def test_a_file_that_is_no_whole_gzip_copy_is_refused(
    world: World, tmp_path: Path, *, cut: str
) -> None:
    download = gzipped(tmp_path, store_bytes(tmp_path, "snapshot", "C1"))
    if cut == "missing":
        download.unlink()
    else:
        whole = download.read_bytes()
        _ = download.write_bytes(b"plain" if cut == "not gzip at all" else whole[: len(whole) // 2])
    target = tmp_path / "restored" / DB_FILE
    run = Terminal(world)

    assert run("restore", file=download, target=target) == 1

    assert ("no file at" if cut == "missing" else "not a gzip file") in run.text
    assert list(target.parent.iterdir()) == []


def test_an_older_copy_is_upgraded_as_it_is_restored(world: World, tmp_path: Path) -> None:
    old = tmp_path / "old"
    old.mkdir()
    build(old, *FIRST_VERSION, FIRST_CHANNEL)
    target = tmp_path / "restored" / DB_FILE
    run = Terminal(world)

    download = gzipped(tmp_path, (old / DB_FILE).read_bytes())
    assert run("restore", file=download, target=target) == 0, run.text

    assert [path.name for path in target.parent.iterdir()] == [DB_FILE]
    with closing(sqlite3.connect(target)) as raw:
        assert raw.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("reader_0002",)
        ]
    assert channels(target) == ["C1"]
    with open_reader(target.parent):
        pass
