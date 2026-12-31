"""The backup plan: any provider that speaks S3 works from settings alone, a failure is typed, and
no error carries the secret."""

from io import BytesIO
from pathlib import Path

import pytest
from botocore.awsrequest import AWSPreparedRequest
from botocore.exceptions import EndpointConnectionError
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from returns.result import Failure, Success

from lazar_library.object_storage import (
    MAX_ATTEMPTS,
    AuthRejected,
    Bucket,
    ObjectKey,
    ObjectMissing,
    Rejected,
    StorageAccess,
    Unavailable,
    bucket_operations,
    connect,
    describe,
)

BUCKET = Bucket("teahouse-backups")
KEY = ObjectKey("snapshots/teahouse-20261017T120000Z.sqlite3.gz")
SIGNING_KEY = "test-secret-not-a-real-key"
ACCESS = StorageAccess("auto", "test-access-key", SIGNING_KEY, "https://s3.example.test")


@pytest.mark.parametrize(
    ("access", "url"),
    [
        (ACCESS, f"https://s3.example.test/{BUCKET}/{KEY}"),
        (
            StorageAccess("auto", "id", SIGNING_KEY, "https://tea.example.test/storage/v1/s3"),
            f"https://tea.example.test/storage/v1/s3/{BUCKET}/{KEY}",
        ),
        (
            StorageAccess("eu-west-1", "id", SIGNING_KEY),
            f"https://{BUCKET}.s3.eu-west-1.amazonaws.com/{KEY}",
        ),
        (
            StorageAccess("eu-west-1", "id", SIGNING_KEY, path_style=True),
            f"https://s3.eu-west-1.amazonaws.com/{BUCKET}/{KEY}",
        ),
    ],
    ids=["a provider's endpoint", "an endpoint with a path", "AWS", "AWS in path style"],
)
def test_each_provider_is_reached_at_the_address_its_settings_name(
    access: StorageAccess, url: str, *, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "https://another-tool.example.test")
    client = connect(access, max_attempts=1)
    asked: list[str] = []

    def refuse(request: AWSPreparedRequest, **_: object) -> None:
        asked.append(request.url)
        raise EndpointConnectionError(endpoint_url=request.url)

    client.meta.events.register("before-send.s3", refuse)
    _ = bucket_operations(client, BUCKET).get_file(KEY, tmp_path / "x")

    assert asked == [url]
    assert SIGNING_KEY not in repr(access)


def test_puts_gets_and_deletes_objects(tmp_path: Path) -> None:
    client = connect(ACCESS)
    bucket = bucket_operations(client, BUCKET)
    upload = tmp_path / "upload.gz"
    _ = upload.write_bytes(b"snapshot bytes")
    download = tmp_path / "download.gz"

    with Stubber(client) as stub:
        stub.add_response(
            "put_object",
            {},
            {"Bucket": BUCKET, "Key": KEY, "Body": ANY, "ContentType": "application/gzip"},
        )
        stub.add_response(
            "get_object",
            {"Body": StreamingBody(BytesIO(b"snapshot bytes"), 14), "ContentLength": 14},
            {"Bucket": BUCKET, "Key": KEY},
        )
        stub.add_response("delete_object", {}, {"Bucket": BUCKET, "Key": KEY})

        assert bucket.put_file(KEY, upload, "application/gzip") == Success(None)
        assert bucket.get_file(KEY, download) == Success(None)
        assert bucket.delete(KEY) == Success(None)
        stub.assert_no_pending_responses()
    assert download.read_bytes() == b"snapshot bytes"


def test_turns_error_responses_into_typed_failures(tmp_path: Path) -> None:
    client = connect(ACCESS)
    bucket = bucket_operations(client, BUCKET)
    download = tmp_path / "download.gz"
    upload = tmp_path / "upload.gz"
    _ = upload.write_bytes(b"x")

    with Stubber(client) as stub:
        stub.add_client_error("get_object", "NoSuchKey", "gone", 404)
        stub.add_client_error("put_object", "InvalidAccessKeyId", "bad key", 403)
        stub.add_client_error("delete_object", "InternalError", "try later", 500)
        stub.add_client_error("put_object", "NoSuchBucket", "no bucket", 404)

        missing = bucket.get_file(KEY, download)
        rejected = bucket.put_file(KEY, upload, "application/gzip")
        failing = bucket.delete(KEY)
        no_bucket = bucket.put_file(KEY, upload, "application/gzip")

    assert missing == Failure(ObjectMissing(KEY))
    assert not download.exists()
    assert rejected == Failure(AuthRejected("PutObject", "InvalidAccessKeyId"))
    assert failing == Failure(Unavailable("DeleteObject", "InternalError: try later"))
    assert no_bucket == Failure(Rejected("PutObject", "NoSuchBucket", "no bucket"))
    assert describe(AuthRejected("PutObject", "InvalidAccessKeyId")) == (
        "the storage rejected the key on PutObject (InvalidAccessKeyId); check the access key, "
        "its secret and what it may do in the bucket"
    )


def test_a_download_that_breaks_off_leaves_no_file(tmp_path: Path) -> None:
    client = connect(ACCESS)
    download = tmp_path / "download.gz"

    with Stubber(client) as stub:
        stub.add_response("get_object", {"Body": StreamingBody(BytesIO(b"snapshot"), 14)})
        cut_short = bucket_operations(client, BUCKET).get_file(KEY, download)

    assert isinstance(cut_short, Failure)
    assert isinstance(cut_short.failure(), Unavailable)
    assert not download.exists()


def test_retries_an_unreachable_endpoint_then_reports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("botocore.endpoint.time.sleep", lambda _seconds: None)
    client = connect(ACCESS)
    attempts: list[str] = []

    def refuse(request: AWSPreparedRequest, **_: object) -> None:
        attempts.append(request.url)
        raise EndpointConnectionError(endpoint_url=request.url)

    client.meta.events.register("before-send.s3.GetObject", refuse)
    download = tmp_path / "download.gz"

    outcome = bucket_operations(client, BUCKET).get_file(KEY, download)

    assert len(attempts) == MAX_ATTEMPTS
    assert isinstance(outcome, Failure)
    failure = outcome.failure()
    assert isinstance(failure, Unavailable)
    assert failure.operation == "GetObject"
    assert failure.detail.startswith("EndpointConnectionError: Could not connect")
    assert SIGNING_KEY not in describe(failure)
    assert not download.exists()


def test_a_caller_can_turn_retries_off_for_a_write_it_must_not_repeat(tmp_path: Path) -> None:
    client = connect(ACCESS, max_attempts=1)
    attempts: list[str] = []

    def lose_response(request: AWSPreparedRequest, **_: object) -> None:
        attempts.append(request.url)
        raise EndpointConnectionError(endpoint_url=request.url)

    client.meta.events.register("before-send.s3.PutObject", lose_response)
    upload = tmp_path / "snapshot.sqlite3.gz"
    _ = upload.write_bytes(b"a snapshot")
    outcome = bucket_operations(client, BUCKET).put_file(KEY, upload, "application/gzip")
    assert len(attempts) == 1
    assert isinstance(outcome, Failure) and isinstance(outcome.failure(), Unavailable)
