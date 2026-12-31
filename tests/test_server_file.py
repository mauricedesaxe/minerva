"""The shared library's plan: who may call is kept in a file beside the store, which the command and
a running server open at the same time. A failure is one line that says what to do."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from threading import Barrier

import pytest

from lazar_library.cli import main
from lazar_library.serving.callers import CallerKind, add, everyone, holder
from lazar_library.serving.server_file import beside
from lazar_library.store import DB_FILE
from lazar_library.store_errors import StoreUnavailable
from tests.served import token_for


@pytest.mark.parametrize("argv", [["list"], ["add", "ada"], ["remove", "ada"]])
def test_access_without_a_data_dir_says_so_in_one_line(
    tmp_path: Path,
    *,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "missing"
    monkeypatch.setenv("LAZAR_LIBRARY_DATA_DIR", str(missing))
    assert main(["access", *argv]) == 1
    out, error = capsys.readouterr()
    assert out == ""
    assert error.startswith(f"Error: no data dir at {missing}")
    assert error.count("\n") == 1


@pytest.mark.parametrize("spoil", [Path.mkdir, partial(Path.touch, mode=0)])
def test_a_server_file_that_cannot_be_opened_is_one_line_too(
    tmp_path: Path,
    *,
    spoil: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("LAZAR_LIBRARY_DATA_DIR", str(tmp_path))
    spoil(beside(tmp_path, DB_FILE).path)
    assert main(["access", "add", "ada"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("Error: the server's file ")
    assert error.count("\n") == 1


def test_a_data_dir_that_cannot_be_written_is_named(tmp_path: Path) -> None:
    tmp_path.chmod(0o500)
    try:
        with pytest.raises(StoreUnavailable, match="cannot be made"):
            _ = token_for(tmp_path, "ada")
    finally:
        tmp_path.chmod(0o700)


def test_removing_someone_from_a_store_nobody_shares_makes_no_file(
    tmp_path: Path, *, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LAZAR_LIBRARY_DATA_DIR", str(tmp_path))
    assert main(["access", "remove", "ada"]) == 1
    assert capsys.readouterr().err == "Error: nobody named ada has a token\n"
    assert list(tmp_path.iterdir()) == []


def test_a_new_file_starts_without_the_log_of_a_lost_one(tmp_path: Path) -> None:
    """As after a crash and a file somebody deleted. The log still holds the old tokens."""
    file = beside(tmp_path, DB_FILE)
    wal = Path(f"{file.path}-wal")
    with file.read() as nobody:
        assert nobody is None
    _ = token_for(tmp_path, "cy")
    with file.read() as still_open:
        assert still_open is not None
        assert still_open.execute("SELECT count(*) FROM callers").fetchone() == (1,)
        old = token_for(tmp_path, "ada")
        log = wal.read_bytes()
    file.path.unlink()
    _ = wal.write_bytes(log)
    _ = token_for(tmp_path, "ben")
    assert holder(file, old) is None
    assert [caller.name for caller in everyone(file)] == ["ben"]


@pytest.mark.parametrize("_round", range(10))
def test_the_first_writers_and_readers_of_a_new_file_do_not_fail_each_other(
    tmp_path: Path, _round: int
) -> None:
    names = [f"agent-{number}" for number in range(8)]
    file, together = beside(tmp_path, DB_FILE), Barrier(2 * len(names))

    def give(name: str) -> str:
        _ = together.wait()
        return token_for(tmp_path, name)

    def look() -> None:
        _ = together.wait()
        for _ in range(20):
            assert holder(file, "lzl_made-up") is None

    with ThreadPoolExecutor(2 * len(names)) as pool:
        tokens = [pool.submit(give, name) for name in names]
        looks = [pool.submit(look) for _ in names]
    assert [look.result() for look in looks] == [None] * len(names)
    assert [holder(file, token.result()) for token in tokens] == names


def test_a_token_check_and_a_change_do_not_wait_for_each_other(tmp_path: Path) -> None:
    """Else one slow check would make a change fail."""
    file = beside(tmp_path, DB_FILE)
    token = token_for(tmp_path, "ada")
    with file.read() as checking:
        assert checking is not None
        _ = checking.execute("BEGIN")
        assert checking.execute("SELECT count(*) FROM callers").fetchone() == (1,)
        _ = add(file, "ben", kind=CallerKind.PERSON, saved_before=False, new_token=False).unwrap()
    with file.write():
        assert holder(file, token) == "ada"
