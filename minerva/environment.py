"""The only module that reads the process environment."""

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, ClassVar
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
)
from pydantic_core import PydanticCustomError
from returns.result import Failure, Result, Success

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_Key = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[!-~]+$")]
"""Printable ASCII with no space. An HTTP client raises on anything else and quotes the key."""
_KEY: TypeAdapter[str] = TypeAdapter(_Key)
_Name = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
]
"""One plain segment, as it becomes part of a file name, an object key or a host name."""
_Endpoint = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, pattern=r"^https?://[A-Za-z0-9.:\[\]-]+(/[A-Za-z0-9._~/-]*)?$"
    ),
    AfterValidator(lambda address: address.rstrip("/")),
]
"""An address, with a path where the provider has one. A user name would reach error texts."""


def _absent_from_the_endpoint(bucket: str, info: ValidationInfo) -> str:  # type: ignore[explicit-any]  # Pydantic exposes Any in ValidationInfo.
    """Providers show a bucket's address with its name at the end, and both clients add it again."""
    if urlsplit(info.data.get("endpoint") or "").path.endswith(f"/{bucket}"):
        raise PydanticCustomError(
            "bucket_in_endpoint", "S3_ENDPOINT ends in this name too. Leave it out there"
        )
    return bucket


_Bucket = Annotated[_Name, AfterValidator(_absent_from_the_endpoint)]


class Settings(BaseModel):  # type: ignore[explicit-any]  # Pydantic exposes Any in its base type.
    """What the command reads. A service's settings may be missing, and its key unusable, until a
    command needs them."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore", frozen=True)

    data_dir: Path = Field(  # type: ignore[pydantic-alias]  # Choice aliases accept older settings.
        alias="MINERVA_DATA_DIR",
        validation_alias=AliasChoices("MINERVA_DATA_DIR", "LAZAR_LIBRARY_DATA_DIR"),
    )
    namespace: _Text | None = Field(  # type: ignore[pydantic-alias]  # Choice aliases accept older settings.
        default=None,
        alias="MINERVA_NAMESPACE",
        validation_alias=AliasChoices("MINERVA_NAMESPACE", "LAZAR_LIBRARY_NAMESPACE"),
    )
    gemini_api_key: str | None = Field(default=None, alias="GEMINI_API_KEY", repr=False)
    turbopuffer_api_key: str | None = Field(default=None, alias="TURBOPUFFER_API_KEY", repr=False)
    turbopuffer_region: _Text | None = Field(default=None, alias="TURBOPUFFER_REGION")


def read_settings() -> Result[Settings, str]:
    try:
        return Success(Settings.model_validate(_given()))
    except ValidationError as error:
        missing = sorted(str(item["loc"][0]) for item in error.errors())
        return Failure("; ".join(f"set {name}" for name in missing))


class BackupSettings(BaseModel):  # type: ignore[explicit-any]  # Pydantic exposes Any in its base type.
    """What `backup` reads, apart from `Settings`, so a mistake here stops no other command. A
    storage setting may be missing until an operation needs it."""

    # A refused value is never repeated, as it may be a key pasted under the wrong name.
    model_config: ClassVar[ConfigDict] = ConfigDict(
        extra="ignore", frozen=True, hide_input_in_errors=True
    )

    endpoint: _Endpoint | None = Field(default=None, alias="S3_ENDPOINT")
    region: _Name | None = Field(default=None, alias="S3_REGION")
    bucket: _Bucket | None = Field(default=None, alias="S3_BUCKET")
    prefix: _Name = Field(default="lazar-library", alias="S3_PREFIX")
    access_key_id: _Key | None = Field(default=None, alias="S3_ACCESS_KEY_ID", repr=False)
    secret_access_key: _Key | None = Field(default=None, alias="S3_SECRET_ACCESS_KEY", repr=False)
    path_style: bool = Field(default=False, alias="S3_PATH_STYLE")
    folder: Path | None = Field(  # type: ignore[pydantic-alias]  # Choice aliases accept older settings.
        default=None,
        alias="MINERVA_BACKUP_DIR",
        validation_alias=AliasChoices("MINERVA_BACKUP_DIR", "LAZAR_LIBRARY_BACKUP_DIR"),
    )
    label: _Name = Field(  # type: ignore[pydantic-alias]  # Choice aliases accept older settings.
        default="lazar-library.backup",
        alias="MINERVA_BACKUP_LABEL",
        validation_alias=AliasChoices("MINERVA_BACKUP_LABEL", "LAZAR_LIBRARY_BACKUP_LABEL"),
    )
    state_home: Path | None = Field(default=None, alias="XDG_STATE_HOME")

    def runtime_dir(self) -> Path:
        """Where Litestream, its config and its socket live."""
        if self.folder is not None:
            return self.folder.absolute()
        home = Path.home()
        if sys.platform == "darwin":
            return home / "Library/Application Support/lazar-library/backup"
        return (self.state_home or home / ".local/state").absolute() / "lazar-library/backup"


def read_backup_settings() -> Result[BackupSettings, str]:
    try:
        return Success(BackupSettings.model_validate(_given()))
    except ValidationError as error:
        return Failure("; ".join(f"{item['loc'][0]}: {item['msg']}" for item in error.errors()))


def inherited_with(added: Mapping[str, str]) -> dict[str, str]:
    """The environment for a program this one starts."""
    return {**os.environ, **added}


def _given() -> dict[str, str]:
    """A variable set to nothing counts as missing."""
    return {name: value for name, value in os.environ.items() if value.strip()}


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
