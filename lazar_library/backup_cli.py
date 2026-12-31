"""Run a backup operation for a command, and wire the `lazar-library` command's own settings."""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import assert_never

from returns.result import Failure, Result, Success

from lazar_library import backup, replica
from lazar_library.backup_input import BackupInput
from lazar_library.environment import BackupSettings
from lazar_library.library import Library
from lazar_library.object_storage import Bucket, MissingSettings, ObjectKey, StorageAccess
from lazar_library.replica_domain import ReplicaSettings, Runtime


@dataclass(frozen=True)
class Answer:
    """What an operation said, instead of printing it."""

    code: int
    output: str
    errors: list[str]
    """Refusals and warnings, and each file a restore moved aside."""


def run_backup(deps: backup.Dependencies, value: BackupInput) -> Answer:
    output: list[str] = []
    errors: list[str] = []
    collected = replace(deps, out=output.append, log=errors.append)
    match value.operation:
        case "install":
            code = backup.install(collected)
        case "uninstall":
            code = backup.uninstall(collected)
        case "status":
            code = backup.status(collected)
        case "restore":
            request = backup.RestoreRequest(
                at=value.at,
                path=value.path,
                key=value.key,
                file=value.file,
                target=value.target,
                replace=value.replace,
            )
            code = backup.restore(collected, request)
        case _:
            assert_never(value.operation)
    return Answer(code, "".join(output), errors)


def command_dependencies(
    library: Library, data_dir: Path, *, settings: BackupSettings
) -> backup.Dependencies:
    """The `lazar-library` command's backup of the store in `data_dir`."""
    folder = data_dir.resolve()
    prefix = settings.prefix
    replication = replica.Dependencies(
        settings=ReplicaSettings(
            data_dir=folder,
            db_file=library.db_file,
            # `_access` refuses a missing bucket before anything uses the empty name.
            bucket=Bucket(settings.bucket or ""),
            pointer=ObjectKey(f"{prefix}/CURRENT"),
            path_prefix=f"{prefix}/replica-",
            runtime=Runtime(
                root=settings.runtime_dir(),
                agents=Path.home() / "Library/LaunchAgents",
                label=settings.label,
            ),
        ),
        access=lambda: _access(settings),
    )
    return backup.Dependencies(replication=replication, schema=library.schema, data_dir=folder)


def _access(given: BackupSettings) -> Result[StorageAccess, MissingSettings]:
    region, key, secret = given.region, given.access_key_id, given.secret_access_key
    if given.bucket and region and key and secret:
        return Success(StorageAccess(region, key, secret, given.endpoint, given.path_style))
    needed = {
        "S3_BUCKET": given.bucket,
        "S3_REGION": region,
        "S3_ACCESS_KEY_ID": key,
        "S3_SECRET_ACCESS_KEY": secret,
    }
    return Failure(MissingSettings(tuple(name for name, value in needed.items() if not value)))
