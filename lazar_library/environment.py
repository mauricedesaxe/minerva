"""The only module that reads the process environment."""

import os
from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from returns.result import Failure, Result, Success

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_KEY: TypeAdapter[str] = TypeAdapter(
    Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[!-~]+$")]
)
"""Printable ASCII with no space. An HTTP client raises on anything else and quotes the key."""


class Settings(BaseModel):
    """What the command reads. A service's settings may be missing, and its key unusable, until a
    command needs them."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", frozen=True)

    data_dir: Path = Field(alias="LAZAR_LIBRARY_DATA_DIR")
    namespace: _Text | None = Field(default=None, alias="LAZAR_LIBRARY_NAMESPACE")
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY", repr=False)
    turbopuffer_api_key: str | None = Field(default=None, alias="TURBOPUFFER_API_KEY", repr=False)
    turbopuffer_region: _Text | None = Field(default=None, alias="TURBOPUFFER_REGION")


def read_settings() -> Result[Settings, str]:
    """A variable set to nothing counts as missing."""
    given = {name: value for name, value in os.environ.items() if value.strip()}
    try:
        return Success(Settings.model_validate(given))
    except ValidationError as error:
        missing = sorted(str(item["loc"][0]) for item in error.errors())
        return Failure("; ".join(f"set {name}" for name in missing))


def usable_key(name: str, value: str) -> Result[str, str]:
    """The key as it is sent. A failure names the variable and never the value."""
    try:
        return Success(_KEY.validate_python(value))
    except ValidationError:
        return Failure(f"{name} holds a space, a line break or another character no key can have")


def git_environment() -> dict[str, str]:
    """This process's environment without `GIT_*`: a hook's variables would point Git at another
    repository. Git neither prompts nor takes a lock another program could wait on."""
    kept = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return kept | {"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
