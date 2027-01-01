"""What a backup command accepts. It imports no S3 client, so parsing a command stays quick."""

from pathlib import Path
from typing import ClassVar, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, model_validator


class BackupInput(BaseModel):
    """One operation, as JSON. A host's command or tool can take it as it is."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True, strict=True)

    operation: Literal["status", "install", "uninstall", "restore"]
    at: AwareDatetime | None = None
    path: str | None = None
    key: str | None = None
    file: Path | None = None
    target: Path | None = None
    replace: bool = False

    @model_validator(mode="after")
    def valid_options(self) -> Self:
        if self.operation != "restore" and any(
            (self.at, self.path, self.key, self.file, self.target, self.replace)
        ):
            raise ValueError("Restore options require operation restore.")
        if self.key is not None and self.file is not None:
            raise ValueError("Choose a snapshot key or a local file, not both.")
        if (self.at is not None or self.path is not None) and (
            self.key is not None or self.file is not None
        ):
            raise ValueError("Replica time and path cannot be combined with a snapshot.")
        return self
