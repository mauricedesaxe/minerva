"""Talk to any storage that speaks S3: AWS S3, Cloudflare R2, Backblaze B2, Garage and others.

`bucket_operations` gives one bucket's operations as an `ObjectBucket`. Each returns a `Result`, so
a rejected key, an unreachable endpoint or a missing object reaches the caller as a typed
`StorageError`. botocore retries transient failures in its standard mode before one gives up.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NewType, assert_never

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionError, HTTPClientError, IncompleteReadError
from returns.result import Failure, Result, Success

if TYPE_CHECKING:
    from types_boto3_s3.client import S3Client

type _Client = S3Client
"""Lazy, so nothing imports the types at run time."""

Bucket = NewType("Bucket", str)
ObjectKey = NewType("ObjectKey", str)

MAX_ATTEMPTS = 5
_TRANSPORT_ERRORS = (ConnectionError, HTTPClientError, IncompleteReadError)
"""botocore's connection, timeout, and truncated-stream failures, raised after its retries."""
_AUTH_STATUSES = frozenset({401, 403})


@dataclass(frozen=True)
class StorageAccess:
    """How to reach a provider, and the key to use there."""

    region: str
    access_key_id: str
    secret_access_key: str = field(repr=False)
    endpoint: str | None = None
    """The provider's S3 address, such as `https://s3.example.com`. None means AWS."""
    path_style: bool = False
    """Name the bucket in the path even without an endpoint. With one, boto3 and Litestream
    already do."""


@dataclass(frozen=True)
class MissingSettings:
    names: tuple[str, ...]
    """As the user knows them, such as the variables the host reads."""


@dataclass(frozen=True)
class AuthRejected:
    operation: str
    code: str


@dataclass(frozen=True)
class ObjectMissing:
    key: ObjectKey


@dataclass(frozen=True)
class Unavailable:
    """The storage stayed unreachable or kept failing server-side through every retry."""

    operation: str
    detail: str


@dataclass(frozen=True)
class Rejected:
    operation: str
    code: str
    message: str


StorageError = MissingSettings | AuthRejected | ObjectMissing | Unavailable | Rejected


@dataclass(frozen=True)
class ObjectBucket:
    """One bucket's operations. Tests swap in a fake with the same shape."""

    put_file: Callable[[ObjectKey, Path, str], Result[None, StorageError]]
    """Upload a local file under a key with a content type, replacing any object there."""
    get_file: Callable[[ObjectKey, Path], Result[None, StorageError]]
    """Download a key to a local path. A failed download leaves no file behind."""
    delete: Callable[[ObjectKey], Result[None, StorageError]]
    """Delete a key. Deleting a key that is already gone succeeds."""


def connect(access: StorageAccess, *, max_attempts: int = MAX_ATTEMPTS) -> _Client:
    """Build a client. Nothing goes over the network yet."""
    config = Config(  # type: ignore[call-arg]  # mypy reports a stub gap at the call, not at the argument.
        retries={"mode": "standard", "total_max_attempts": max_attempts},
        # boto3 1.36 began sending aws-chunked uploads with trailing checksums by default, which
        # some providers reject. Checksums only where the S3 API requires them.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
        # Without this, no endpoint could mean one from the user's own AWS settings. Litestream
        # gets the same through `replica_domain.NO_OTHER_ENDPOINT`.
        ignore_configured_endpoint_urls=True,  # pyright: ignore[reportCallIssue]  # Missing from its stubs.
        s3={"addressing_style": "path"} if access.path_style else None,
    )
    return boto3.client(
        "s3",
        endpoint_url=access.endpoint,
        region_name=access.region,
        aws_access_key_id=access.access_key_id,
        aws_secret_access_key=access.secret_access_key,
        config=config,
    )


def bucket_operations(client: _Client, name: Bucket) -> ObjectBucket:
    def put_file(key: ObjectKey, path: Path, *, content_type: str) -> Result[None, StorageError]:
        def upload() -> None:
            with path.open("rb") as body:
                _ = client.put_object(Bucket=name, Key=key, Body=body, ContentType=content_type)

        return _attempt("PutObject", key=key, call=upload)

    def get_file(key: ObjectKey, path: Path) -> Result[None, StorageError]:
        def download() -> None:
            response = client.get_object(Bucket=name, Key=key)
            with path.open("wb") as target:
                for chunk in response["Body"].iter_chunks():
                    _ = target.write(chunk)

        downloaded = _attempt("GetObject", key=key, call=download)
        if isinstance(downloaded, Failure):
            path.unlink(missing_ok=True)
        return downloaded

    def delete(key: ObjectKey) -> Result[None, StorageError]:
        def remove() -> None:
            _ = client.delete_object(Bucket=name, Key=key)

        return _attempt("DeleteObject", key=key, call=remove)

    return ObjectBucket(
        put_file=lambda key, path, content_type: put_file(key, path, content_type=content_type),
        get_file=get_file,
        delete=delete,
    )


def _attempt[T](
    operation: str, *, key: ObjectKey, call: Callable[[], T]
) -> Result[T, StorageError]:
    try:
        return Success(call())
    except ClientError as error:
        return Failure(_classify(operation, key=key, error=error))
    except _TRANSPORT_ERRORS as error:
        return Failure(Unavailable(operation, f"{type(error).__name__}: {error}"))


def _classify(operation: str, *, key: ObjectKey, error: ClientError) -> StorageError:
    details = error.response.get("Error", {})
    code = details.get("Code", "")
    message = details.get("Message", "")
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
    if code in {"NoSuchKey", "404"}:
        return ObjectMissing(key)
    if status in _AUTH_STATUSES:
        return AuthRejected(operation, code or str(status))
    if status >= 500 or code == "SlowDown":
        return Unavailable(operation, f"{code or status}: {message}".rstrip(": "))
    return Rejected(operation, code, message)


def describe(error: StorageError) -> str:
    """A one-line reason for a log or an error message. It never carries a credential value."""
    match error:
        case MissingSettings(names):
            return f"storage settings are missing: set {', '.join(names)}"
        case AuthRejected(operation, code):
            return (
                f"the storage rejected the key on {operation} ({code}); check the access key, its "
                + "secret and what it may do in the bucket"
            )
        case ObjectMissing(key):
            return f"no object at {key}"
        case Unavailable(operation, detail):
            return f"the storage was unavailable for {operation}: {detail}"
        case Rejected(operation, code, message):
            return f"the storage refused {operation}: {code} {message}".rstrip()
        case _:
            assert_never(error)
