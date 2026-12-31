"""The backup plan: a host that moves its backup to this library keeps its running job, because the
files it reads stay byte for byte the same. And whatever a setting holds, Litestream reads back
exactly that."""

import json
import plistlib
import random
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel, ConfigDict, Field

from lazar_library.object_storage import Bucket, ObjectKey, StorageAccess
from lazar_library.replica_domain import (
    Pointer,
    ReplicaPath,
    ReplicaSettings,
    Runtime,
    configured,
    parse_pointer,
    render_config,
    render_plist,
)
from tests.backup_world import SAVED

HOME = Path("/Users/reader")
JOB = ReplicaSettings(
    data_dir=HOME / "teahouse data",
    db_file="teahouse.sqlite3",
    bucket=Bucket("teahouse-backups"),
    pointer=ObjectKey("replica/CURRENT"),
    path_prefix="replica/teahouse-",
    runtime=Runtime(
        HOME / "Library/Application Support/teahouse/replica",
        HOME / "Library/LaunchAgents",
        "org.example.teahouse.replica",
    ),
)
JOB_ACCESS = StorageAccess(
    "auto",
    "made-up-id",
    'made-up "secret" $HOME \\ é',
    "https://acct123.r2.cloudflarestorage.com",
)
JOB_PATH = ReplicaPath("replica/teahouse-20261021T080000Z")


def test_the_files_of_a_job_already_running_stay_byte_for_byte_the_same() -> None:
    assert render_config(JOB, JOB_ACCESS, path=JOB_PATH) == (SAVED / "litestream.yml").read_text()
    assert (
        render_plist(JOB.runtime, endpoint=JOB_ACCESS.endpoint)
        == (SAVED / "agent.plist").read_bytes()
    )
    assert Pointer(JOB_PATH, str(JOB.store)).render() == (SAVED / "CURRENT").read_text()


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Socket(_Model):
    enabled: bool
    path: str


class _Replica(_Model):
    type: str
    bucket: str
    path: str
    endpoint: str | None = None
    region: str
    force_path_style: bool = Field(default=False, alias="force-path-style")
    access_key_id: str = Field(alias="access-key-id")
    secret_access_key: str = Field(alias="secret-access-key")


class _Database(_Model):
    path: str
    replica: _Replica


class _Config(_Model):
    socket: _Socket
    snapshot: dict[str, str]
    logging: dict[str, str | bool]
    dbs: list[_Database]


AWKWARD = (
    *" \t\"'\\$`{}[]#&*!|>%@,:?-~=",
    *"\r\x00\x07\x1b\x7f\x85\xa0\u2028\ufeff",
    *("null", "yes", "1e3", "${HOME}", "é", "雪", "🍵", ": ", " #", "---"),
)
SEED = 20261021
CASES = 2000


def _text(chance: random.Random, *, without: str = "") -> str:
    pieces = [chance.choice((*AWKWARD, *"abcXYZ019")) for _ in range(chance.randrange(1, 12))]
    return "".join(piece for piece in pieces if piece not in without) or "a"


def test_litestream_reads_back_exactly_the_settings_it_was_given() -> None:
    """Rule: whatever text the settings hold, the config names exactly that store, bucket, path,
    endpoint, region and key. PyYAML reads the file here, as a second, independent reader."""
    chance = random.Random(SEED)  # noqa: S311  # Made-up settings, not a key.
    for _ in range(CASES):
        settings = ReplicaSettings(
            data_dir=Path("/") / _text(chance, without="\x00"),
            db_file=_text(chance, without="\x00"),
            bucket=Bucket(_text(chance)),
            pointer=ObjectKey("CURRENT"),
            path_prefix=_text(chance),
            runtime=Runtime(Path("/") / _text(chance, without="\x00"), Path("/agents"), "label"),
        )
        access = StorageAccess(
            region=_text(chance),
            access_key_id=_text(chance),
            secret_access_key=_text(chance),
            endpoint=chance.choice((None, _text(chance))),
            path_style=chance.choice((True, False)),
        )
        path = ReplicaPath(f"{settings.path_prefix}20261021T080000Z")

        text = render_config(settings, access, path=path)

        read = _Config.model_validate(yaml.safe_load(text))
        [database] = read.dbs
        assert read.socket == _Socket(enabled=True, path=str(settings.runtime.socket))
        assert database.path == str(settings.store)
        assert database.replica.model_dump() == {
            "type": "s3",
            "bucket": settings.bucket,
            "path": path,
            "endpoint": access.endpoint,
            "region": access.region,
            "force_path_style": access.path_style,
            "access_key_id": access.access_key_id,
            "secret_access_key": access.secret_access_key,
        }, json.dumps(text)
        assert configured(text) == (path, str(settings.store))


def test_launchd_reads_back_the_paths_it_was_given() -> None:
    spaced = Runtime(Path("/Users/reader/été & <tea>"), Path("/agents"), "org.example.tea")
    agent = plistlib.loads(render_plist(spaced, endpoint=None))
    assert agent["ProgramArguments"][0] == "/Users/reader/été & <tea>/litestream-0.5.17"
    assert agent["EnvironmentVariables"] == {"AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "replica/teahouse-20261021T080000Z\n",
        "snapshots/../elsewhere\n/data/teahouse.sqlite3\n",
        "replica/teahouse-20261021T080000Z/../other\n/data/teahouse.sqlite3\n",
        "replica/another-20261021T080000Z\n/data/teahouse.sqlite3\n",
    ],
)
def test_a_pointer_that_names_no_replica_path_of_this_host_is_refused(text: str) -> None:
    assert parse_pointer(text, path_prefix="replica/teahouse-").value_or(None) is None
