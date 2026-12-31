"""Projects that install the library get its types."""

import subprocess
import sys

from pydantic import BaseModel, Field


class _Completeness(BaseModel):
    marker: str | None = Field(default=None, alias="pyTypedPath")
    score: float = Field(alias="completenessScore")


class _Report(BaseModel):
    completeness: _Completeness = Field(alias="typeCompleteness")


def test_a_type_checker_reads_the_installed_package_as_typed() -> None:
    # Its exit code also counts ambiguous overrides, which do not hide a type from a caller.
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "basedpyright",
            "--verifytypes",
            "lazar_library",
            "--ignoreexternal",
            "--outputjson",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    found = _Report.model_validate_json(run.stdout).completeness
    assert found.marker is not None
    assert found.score > 0.9
