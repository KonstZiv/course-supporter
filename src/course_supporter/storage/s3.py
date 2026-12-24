"""Async S3 client for MinIO/S3 object storage."""

from __future__ import annotations

import re
import tempfile
from collections.abc import AsyncIterator, Collection
from pathlib import Path, PurePosixPath
from types import TracebackType
from typing import Any
from urllib.parse import urlparse

import anyio
import structlog
from aiobotocore.session import get_session as get_aio_session
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from fastapi import UploadFile

logger = structlog.get_logger()

MULTIPART_CHUNK_SIZE = 10 * 1024 * 1024  # 10 MB
MULTIPART_THRESHOLD = 50 * 1024 * 1024  # 50 MB
DOWNLOAD_CHUNK_SIZE = 64 * 1024  # 64 KB

# Flat presigned-GET validity for student-portal media delivery (Phase 6
# T3, KD17): 300 min = 2x the 150-min maximum material length. The single
# source of truth for the media-fetch TTL — deliberately NOT derived from
# ``duration_sec`` (KD17 decoupled the link lifetime from the media length;
# one constant covers every media kind). A session outliving the TTL → page
# reload re-issues a fresh link; seamless in-player refresh is DD-6-B.
PRESIGNED_GET_TTL_SEC = 300 * 60  # 18000 s


_SIGNED_QUERY = re.compile(r"\?[^?]*(?:X-Amz-Signature|AWSAccessKeyId)=.*\Z", re.DOTALL)
"""The query of a presigned link (SigV4 or the older SigV2)."""


def sanitize_s3_key(filename: str) -> str:
    """Strip directory components from a filename for safe S3 key composition.

    Prevents path traversal: inputs like ``../../etc/passwd`` collapse to
    ``passwd``. Empty or dot-only names (``""``, ``"."``, ``".."``) fall
    back to ``upload``. POSIX-only semantics — backslash is preserved
    verbatim (S3 allows it in keys).
    """
    name = PurePosixPath(filename).name
    if not name or name in {".", ".."}:
        return "upload"
    return name


class S3Client:
    """Async S3 client wrapping aiobotocore.

    Usage::

        async with S3Client(endpoint, access_key, secret_key, bucket) as s3:
            url = await s3.upload_file("key.pdf", data, "application/pdf")
    """

    def __init__(
        self,
        endpoint_url: str,
        access_key: str,
        secret_key: str,
        bucket: str,
    ) -> None:
        self._endpoint_url = endpoint_url.rstrip("/")
        self._access_key = access_key
        self._secret_key = secret_key
        self._bucket = bucket
        self._session = get_aio_session()
        self._client_ctx: Any = None
        self._client: Any = None

    async def open(self) -> None:
        """Create the underlying aiobotocore client (idempotent)."""
        if self._client is not None:
            return
        self._client_ctx = self._session.create_client(
            "s3",
            endpoint_url=self._endpoint_url,
            aws_access_key_id=self._access_key,
            aws_secret_access_key=self._secret_key,
            config=BotoConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
            ),
        )
        self._client = await self._client_ctx.__aenter__()

    async def close(self) -> None:
        """Close the underlying aiobotocore client."""
        if self._client_ctx is not None:
            await self._client_ctx.__aexit__(None, None, None)
            self._client_ctx = None
            self._client = None

    async def __aenter__(self) -> S3Client:
        """Create and enter the S3 client context."""
        await self.open()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close the S3 client context."""
        await self.close()

    def get_object_url(self, key: str) -> str:
        """Return the path-style URL for an S3 object key.

        Encapsulates the ``endpoint/bucket/key`` composition so callers
        do not reach into private attributes of S3Client.
        """
        return f"{self._endpoint_url}/{self._bucket}/{key}"

    async def upload_file(
        self,
        key: str,
        data: bytes,
        content_type: str,
    ) -> str:
        """Upload file to S3 bucket.

        Args:
            key: Object key (path) in the bucket.
            data: File content as bytes.
            content_type: MIME type of the file.

        Returns:
            The S3 object URL.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        await self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        url = self.get_object_url(key)
        logger.info("s3_upload", key=key, content_type=content_type)
        return url

    async def upload_stream(
        self,
        stream: AsyncIterator[bytes],
        key: str,
        content_type: str,
        *,
        chunk_size: int = MULTIPART_CHUNK_SIZE,
    ) -> int:
        """Stream upload to S3 via multipart upload.

        Args:
            stream: Async iterator yielding bytes chunks.
            key: S3 object key.
            content_type: MIME type.
            chunk_size: Size of each multipart part.

        Returns:
            Total bytes uploaded.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        response = await self._client.create_multipart_upload(
            Bucket=self._bucket,
            Key=key,
            ContentType=content_type,
        )
        upload_id: str = response["UploadId"]

        parts: list[dict[str, object]] = []
        part_number = 1
        total_bytes = 0
        buffer = bytearray()

        try:
            async for data in stream:
                buffer.extend(data)
                total_bytes += len(data)

                while len(buffer) >= chunk_size:
                    chunk = bytes(buffer[:chunk_size])
                    buffer = bytearray(buffer[chunk_size:])

                    part_resp = await self._client.upload_part(
                        Bucket=self._bucket,
                        Key=key,
                        UploadId=upload_id,
                        PartNumber=part_number,
                        Body=chunk,
                    )
                    parts.append(
                        {
                            "ETag": part_resp["ETag"],
                            "PartNumber": part_number,
                        }
                    )
                    part_number += 1

            # Upload remaining buffer
            if buffer:
                part_resp = await self._client.upload_part(
                    Bucket=self._bucket,
                    Key=key,
                    UploadId=upload_id,
                    PartNumber=part_number,
                    Body=bytes(buffer),
                )
                parts.append(
                    {
                        "ETag": part_resp["ETag"],
                        "PartNumber": part_number,
                    }
                )

            await self._client.complete_multipart_upload(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )

            logger.info(
                "s3_multipart_upload",
                key=key,
                total_bytes=total_bytes,
                parts=len(parts),
            )
            return total_bytes

        except Exception:
            await self._client.abort_multipart_upload(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
            )
            raise

    async def upload_smart(
        self,
        stream: AsyncIterator[bytes],
        key: str,
        content_type: str,
        *,
        file_size: int | None = None,
    ) -> tuple[str, int]:
        """Choose upload strategy based on file size hint.

        Uses simple put_object for small files (< 50 MB),
        multipart streaming for large files.

        Args:
            stream: Async iterator yielding bytes chunks.
            key: S3 object key.
            content_type: MIME type.
            file_size: Optional file size hint.

        Returns:
            Tuple of (S3 URL, total bytes uploaded).
        """
        if file_size is not None and file_size < MULTIPART_THRESHOLD:
            # Small file — collect and use simple upload
            chunks: list[bytes] = []
            async for chunk in stream:
                chunks.append(chunk)
            data = b"".join(chunks)
            url = await self.upload_file(key, data, content_type)
            return url, len(data)

        # Large or unknown size — streaming multipart
        total = await self.upload_stream(stream, key, content_type)
        url = self.get_object_url(key)
        return url, total

    def extract_key(self, url: str) -> str | None:
        """Extract S3 object key from a full S3 URL.

        Supports both path-style (``endpoint/bucket/key``) and
        virtual-host style (``bucket.endpoint/key``) URLs.

        The inverse of :meth:`get_object_url`, which writes the key as it is:
        everything after the bucket is the key, ``#``, ``?`` and ``;``
        included (a file name may hold them). Only the query of a presigned
        link is not part of it.

        Args:
            url: Potential S3 URL.

        Returns:
            Object key if the URL belongs to this client's endpoint/bucket,
            ``None`` otherwise.
        """
        scheme, _, address = url.partition("://")
        host, _, path = address.partition("/")
        if not scheme or not host:
            return None
        path = _SIGNED_QUERY.sub("", path.lstrip("/"))
        endpoint_host = urlparse(self._endpoint_url).netloc

        # Path-style: endpoint/bucket/key (MinIO, B2 path-style)
        bucket_prefix = f"{self._bucket}/"
        if host == endpoint_host and path.startswith(bucket_prefix):
            return path.removeprefix(bucket_prefix)

        # Virtual-host style: bucket.endpoint/key (AWS, B2 virtual-host)
        if host == f"{self._bucket}.{endpoint_host}":
            return path or None

        return None

    async def download_file(
        self,
        key: str,
        dest: Path | None = None,
    ) -> Path:
        """Download an object from S3 to a local file.

        Streams the response body in chunks to avoid loading
        the entire file into memory.

        Args:
            key: Object key in the bucket.
            dest: Destination path. If ``None``, a temporary file
                with the same suffix as the key is created.

        Returns:
            Path to the downloaded file.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        log = structlog.get_logger()
        try:
            response = await self._client.get_object(
                Bucket=self._bucket,
                Key=key,
            )
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            log.error(
                "s3_download_failed",
                key=key,
                bucket=self._bucket,
                error_code=error_code,
                error=str(e),
            )
            raise

        is_temp = dest is None
        if dest is None:
            suffix = Path(key).suffix
            tmp = tempfile.NamedTemporaryFile(  # noqa: SIM115
                delete=False, suffix=suffix
            )
            dest = Path(tmp.name)
            tmp.close()

        try:
            async with (
                response["Body"] as stream,
                await anyio.Path(dest).open("wb") as fh,
            ):
                # aiobotocore StreamingBody has iter_chunks();
                # raw aiohttp ClientResponse (some S3 providers) has
                # content.iter_chunked().  Support both.
                if hasattr(stream, "iter_chunks"):
                    async for chunk in stream.iter_chunks(DOWNLOAD_CHUNK_SIZE):
                        await fh.write(chunk)
                elif hasattr(stream, "content"):
                    async for chunk in stream.content.iter_chunked(
                        DOWNLOAD_CHUNK_SIZE,
                    ):
                        await fh.write(chunk)
                else:
                    msg = (
                        f"Unsupported S3 stream type: {type(stream).__name__}. "
                        "Expected StreamingBody or aiohttp ClientResponse."
                    )
                    raise TypeError(msg)
        except Exception:
            # Clean up only self-created temp files on download failure.
            # Caller-provided dest is left for the caller to manage.
            # NOTE: _resolve_s3_url handles cleanup *after* a successful
            # download; this branch covers partial-download failures where
            # the caller never receives the path.
            if is_temp:
                await anyio.Path(dest).unlink(missing_ok=True)
            raise

        log = structlog.get_logger()
        log.info("s3_download", key=key, dest=str(dest))
        return dest

    async def check_connectivity(self) -> None:
        """Verify S3 bucket is accessible."""
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        await self._client.head_bucket(Bucket=self._bucket)

    async def generate_presigned_url(
        self,
        key: str,
        content_type: str,
        *,
        expires_in: int = 3600,
    ) -> str:
        """Generate a presigned PUT URL for direct client upload.

        Args:
            key: Target object key in the bucket.
            content_type: Expected MIME type of the upload.
            expires_in: URL validity in seconds (default 1 hour).

        Returns:
            Presigned PUT URL string.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        url: str = await self._client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": self._bucket,
                "Key": key,
                "ContentType": content_type,
            },
            ExpiresIn=expires_in,
        )
        logger.info("s3_presigned_url", key=key, expires_in=expires_in)
        return url

    async def generate_presigned_get_url(
        self,
        key: str,
        *,
        expires_in: int = PRESIGNED_GET_TTL_SEC,
        content_disposition: str | None = None,
        response_content_type: str | None = None,
    ) -> str:
        """Generate a presigned GET URL for direct client read (Phase 6 T3).

        The read-side sibling of :meth:`generate_presigned_url` (which
        signs ``put_object``): this signs ``get_object`` so the URL drops
        straight into an ``<img>`` / ``<video>`` element and the browser
        issues Range requests to S3 directly — the backend never proxies
        media bytes (KD17). Unlike the PUT variant, ``ContentType`` is not
        a signed parameter; the object's stored ``Content-Type`` (e.g.
        ``image/webp`` for persisted slides) drives the browser render. A
        caller may override that stored type per-request via
        ``response_content_type`` (signed as ``ResponseContentType``) when it
        is wrong or missing a charset — UTF-8 text served without one renders
        as mojibake.

        Args:
            key: Object key to sign for reading.
            expires_in: URL validity in seconds (default
                :data:`PRESIGNED_GET_TTL_SEC` = 300 min, the flat KD17 TTL).
            content_disposition: Optional ``Content-Disposition`` value
                signed as ``ResponseContentDisposition`` — S3 then serves
                the object with that header. ``None`` (default) keeps the
                legacy behavior byte-identical for every existing caller.
                Code materials pass ``attachment; ...`` per the ratified
                R3 security norm (download-only, never rendered in-page).
            response_content_type: Optional ``Content-Type`` signed as
                ``ResponseContentType`` — S3 then serves the object with that
                header, overriding the stored one. ``None`` (default) keeps the
                legacy behavior byte-identical for every existing caller. Text
                materials pass ``text/plain; charset=utf-8`` etc. so the browser
                reads UTF-8 instead of guessing a single-byte codepage.

        Returns:
            Presigned GET URL string.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        params: dict[str, str] = {"Bucket": self._bucket, "Key": key}
        if content_disposition is not None:
            params["ResponseContentDisposition"] = content_disposition
        if response_content_type is not None:
            params["ResponseContentType"] = response_content_type
        url: str = await self._client.generate_presigned_url(
            "get_object",
            Params=params,
            ExpiresIn=expires_in,
        )
        logger.info("s3_presigned_get_url", key=key, expires_in=expires_in)
        return url

    async def head_object(self, key: str) -> dict[str, Any]:
        """Get object metadata without downloading content.

        Args:
            key: Object key in the bucket.

        Returns:
            Dict with ContentLength, ContentType, LastModified, etc.

        Raises:
            ClientError: If the object does not exist (404).
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        result: dict[str, Any] = await self._client.head_object(
            Bucket=self._bucket,
            Key=key,
        )
        return result

    async def get_object(self, key: str, *, log_key: bool = True) -> bytes:
        """Download an object from S3 and return its full body in memory.

        Distinct from :meth:`download_file` (which streams to a local
        path): this returns ``bytes`` directly for callers that need
        the body in memory (Stage 1 security pipeline, raw_hash compute
        post presigned-URL confirm). Bounded by ``AUTHORED_POLICY``
        size caps at the call-site; not safe for arbitrary multi-GB
        objects.

        Args:
            key: Object key in the bucket.
            log_key: False keeps the key out of the failure's log line — for a
                key that carries a person's file name (student deletion).

        Returns:
            Full object body as ``bytes``.

        Raises:
            ClientError: If the object does not exist or fetch fails.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        log = structlog.get_logger()
        try:
            response = await self._client.get_object(
                Bucket=self._bucket,
                Key=key,
            )
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            log.error(
                "s3_get_object_failed",
                key=key if log_key else "<withheld>",
                bucket=self._bucket,
                error_code=error_code,
                error=str(e),
            )
            raise

        body: bytes = await response["Body"].read()
        return body

    async def delete_object(self, key: str, *, log_key: bool = True) -> None:
        """Delete a single object from the bucket.

        Args:
            key: Object key to delete.
            log_key: False keeps the key out of the log line — for a key that
                carries a person's file name (student deletion).
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        await self._client.delete_object(Bucket=self._bucket, Key=key)
        logger.info("s3_delete", key=key if log_key else "<withheld>")

    async def copy_object(self, source_key: str, dest_key: str) -> None:
        """Copy an object to another key in the same bucket, server-side.

        The bytes are not read here and do not change. Nothing is logged: the
        caller (student deletion) copies away from a key that carries a
        person's file name, and logs its own line without the keys.

        Args:
            source_key: Key of the object to copy.
            dest_key: Key the copy is written to (replaced if it exists).
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        await self._client.copy_object(
            Bucket=self._bucket,
            Key=dest_key,
            CopySource={"Bucket": self._bucket, "Key": source_key},
        )

    async def list_objects(self, prefix: str) -> list[dict[str, Any]]:
        """List objects with a given prefix.

        Args:
            prefix: Key prefix to filter by (e.g. ``tenants/{tid}/``).

        Returns:
            List of dicts with ``key``, ``size``, ``last_modified`` fields.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        objects: list[dict[str, Any]] = []
        paginator = self._client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                objects.append(
                    {
                        "key": obj["Key"],
                        "size": obj["Size"],
                        "last_modified": obj["LastModified"],
                    }
                )
        return objects

    async def iter_object_pages(
        self, *, skip_top_level: Collection[str] = ()
    ) -> AsyncIterator[list[dict[str, Any]]]:
        """Walk the whole bucket page by page, never entering the skipped prefixes.

        The top level is listed with a delimiter first, so a skipped prefix
        (``"homework/"``) is not even listed — only its name is seen. Objects
        that sit at the root, with no ``/`` in the key, come first.

        Args:
            skip_top_level: Top-level prefixes to leave out, each with its
                trailing ``/``.

        Yields:
            Non-empty pages of dicts with ``key``, ``size``, ``last_modified``.
            No key is logged here.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        def as_page(contents: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                {
                    "key": obj["Key"],
                    "size": obj["Size"],
                    "last_modified": obj["LastModified"],
                }
                for obj in contents
            ]

        paginator = self._client.get_paginator("list_objects_v2")
        top_level: list[str] = []
        async for page in paginator.paginate(Bucket=self._bucket, Delimiter="/"):
            if root := as_page(page.get("Contents", [])):
                yield root
            top_level.extend(p["Prefix"] for p in page.get("CommonPrefixes", []))

        for prefix in top_level:
            if prefix in skip_top_level:
                continue
            async for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix):
                if inner := as_page(page.get("Contents", [])):
                    yield inner

    async def get_usage(self, prefix: str) -> tuple[int, int]:
        """Calculate total storage usage for a prefix.

        Args:
            prefix: Key prefix (e.g. ``tenants/{tid}/``).

        Returns:
            Tuple of (total_bytes, file_count).
        """
        objects = await self.list_objects(prefix)
        total_bytes = sum(obj["size"] for obj in objects)
        return total_bytes, len(objects)

    async def ensure_bucket(self) -> None:
        """Verify that the bucket exists.

        On B2/production the bucket must be pre-created via provider console.
        On MinIO/dev the bucket is created by minio-init container.
        """
        if self._client is None:
            msg = "S3Client not initialized. Use 'async with S3Client(...)'"
            raise RuntimeError(msg)

        try:
            await self._client.head_bucket(Bucket=self._bucket)
            logger.info("s3_bucket_verified", bucket=self._bucket)
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "")
            if error_code in ("404", "NoSuchBucket"):
                logger.error(
                    "s3_bucket_not_found",
                    bucket=self._bucket,
                    hint="Create in B2 console or check minio-init in dev",
                )
            raise


async def upload_file_chunks(
    file: UploadFile,
    chunk_size: int = MULTIPART_CHUNK_SIZE,
) -> AsyncIterator[bytes]:
    """Async generator yielding chunks from a FastAPI UploadFile."""
    while True:
        data = await file.read(chunk_size)
        if not data:
            break
        yield data
