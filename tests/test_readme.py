"""The README's example program is what a newcomer copies first, so it has to run as written."""

import json
import re
import subprocess
import sys
from pathlib import Path

README = Path(__file__).parents[1] / "README.md"


def test_the_example_program_saves_and_lists_its_own_records(tmp_path: Path) -> None:
    [program] = re.findall(r"```python\n(.*?)```", README.read_text(), flags=re.DOTALL)
    script = tmp_path / "teahouse.py"
    _ = script.write_text(program)

    def run(*arguments: str, record: dict[str, object] | None = None) -> str:
        done = subprocess.run(  # noqa: S603  # The README's own program, in a temporary folder.
            [sys.executable, str(script), *arguments],
            input=json.dumps(record),
            env={
                "HOME": str(tmp_path),
                "LAZAR_LIBRARY_DATA_DIR": str(tmp_path),
                "PYTHONPATH": str(README.parent),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    records: tuple[tuple[str, str, dict[str, object]], ...] = (
        ("recipe", "mint-tea", {"minutes": 5}),
        (
            "note",
            "tasting:first-flush",
            {
                "kind": "tasting",
                "project": "teahouse",
                "status": "draft",
                "effective_on": "2026-12-30",
            },
        ),
    )
    for collection, key, data in records:
        record: dict[str, object] = {
            "collection": collection,
            "key": key,
            "title": "Tea",
            "text": "",
            "data": data,
        }
        _ = run("put", "--request-key", key, record=record)
        assert f'"key": "{key}"' in run("list", collection)
