"""S3 storage backend for the #124 storage seam.

Issue #124 replaces the four local-only helpers in worker/common/storage.py
with a StorageBackend seam addressed by s3://bucket/key URIs. S3Backend talks
to any S3-compatible object store (MinIO is the reference implementation);
the coordinator issues scoped credentials (P2) and workers move blobs
directly — the coordinator never proxies blob traffic.

Worker-side module; tests run against a real loopback MinIO started by
worker/common/tests/conftest.py.
"""

from abc import ABC, abstractmethod
from pathlib import Path
from urllib.parse import urlparse

import boto3


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Split an s3://bucket/key URI into (bucket, key)."""
    parsed = urlparse(uri)
    if parsed.scheme != "s3":
        raise ValueError(f"not an s3:// URI: {uri}")
    bucket = parsed.netloc
    key = parsed.path.lstrip("/")
    if not bucket or not key:
        raise ValueError(f"s3:// URI needs both a bucket and a key: {uri}")
    return bucket, key


class StorageBackend(ABC):
    """Blob-storage seam for issue #124: get/put/list/delete over s3:// URIs.

    Production code paths use S3Backend only; LocalBackend is a test fake.
    """

    @abstractmethod
    def get(self, uri: str) -> bytes:
        """Return the bytes stored at the s3:// URI."""

    @abstractmethod
    def put(self, uri: str, data: bytes) -> None:
        """Store data at the s3:// URI."""

    @abstractmethod
    def list(self, uri_prefix: str) -> list[str]:
        """Return sorted s3:// URIs of all objects under the prefix."""

    @abstractmethod
    def delete(self, uri: str) -> None:
        """Delete the object at the s3:// URI (idempotent)."""


class S3Backend(StorageBackend):
    """get/put against s3://bucket/key URIs on an S3-compatible store.

    ``bucket`` is the backend's bucket (the scoped-credential work in P2
    keys off it); put/get address objects by full s3:// URI.
    """

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        region: str = "us-east-1",
        access_key: str = "",
        secret_key: str = "",
    ) -> None:
        self.bucket = bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url or None,
            region_name=region,
            aws_access_key_id=access_key or None,
            aws_secret_access_key=secret_key or None,
        )

    def put(self, uri: str, data: bytes) -> None:
        """Store ``data`` at the s3:// URI."""
        bucket, key = parse_s3_uri(uri)
        self._client.put_object(Bucket=bucket, Key=key, Body=data)

    def get(self, uri: str) -> bytes:
        """Return the bytes stored at the s3:// URI."""
        bucket, key = parse_s3_uri(uri)
        return self._client.get_object(Bucket=bucket, Key=key)["Body"].read()

    def delete(self, uri: str) -> None:
        """Delete the object at the s3:// URI (idempotent, like S3)."""
        bucket, key = parse_s3_uri(uri)
        self._client.delete_object(Bucket=bucket, Key=key)

    def list(self, uri_prefix: str) -> list[str]:
        """Return sorted s3:// URIs of every object under ``uri_prefix``.

        The prefix may be a bucket root (``s3://bucket/``). A prefix with no
        matching objects returns an empty list.
        """
        parsed = urlparse(uri_prefix)
        if parsed.scheme != "s3":
            raise ValueError(f"not an s3:// URI: {uri_prefix}")
        bucket = parsed.netloc
        if not bucket:
            raise ValueError(f"s3:// URI needs a bucket: {uri_prefix}")
        prefix = parsed.path.lstrip("/")
        paginator = self._client.get_paginator("list_objects_v2")
        uris = []
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                uris.append(f"s3://{bucket}/{obj['Key']}")
        return sorted(uris)


class LocalBackend(StorageBackend):
    """Test-only fake: maps s3://bucket/key URIs onto a local directory.

    Issue #124: "No local-file fallback in production code. The local
    backend is a test fake only." Production paths must use S3Backend.
    """

    def __init__(self, root_dir):
        self._root = Path(root_dir)

    def _path(self, uri: str) -> Path:
        bucket, key = parse_s3_uri(uri)
        return self._root / bucket / key

    def put(self, uri: str, data: bytes) -> None:
        """Store data at the s3:// URI, under the root directory."""
        path = self._path(uri)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def get(self, uri: str) -> bytes:
        """Return the bytes stored at the s3:// URI."""
        return self._path(uri).read_bytes()

    def list(self, uri_prefix: str) -> list[str]:
        """Return sorted s3:// URIs under the prefix (string-prefix match)."""
        bucket, prefix = parse_s3_uri(uri_prefix)
        wanted = f"s3://{bucket}/{prefix}"
        uris = []
        for path in sorted(self._root.rglob("*")):
            if not path.is_file():
                continue
            uri = f"s3://{path.relative_to(self._root).as_posix()}"
            if uri.startswith(wanted):
                uris.append(uri)
        return uris

    def delete(self, uri: str) -> None:
        """Delete the object at the s3:// URI (idempotent, like S3)."""
        self._path(uri).unlink(missing_ok=True)