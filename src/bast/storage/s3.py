"""The S3-compatible disk: AWS S3, DigitalOcean Spaces, Cloudflare R2, MinIO, on aiobotocore
(install `bast[s3]`; `bast.storage` itself imports without it).

    S3Disk("uploads", bucket="my-app", region="nyc3", endpoint="https://nyc3.digitaloceanspaces.com",
           key="...", secret="...")

Addressing: `path_style=True` puts the bucket in the URL path (MinIO without a bucket domain);
otherwise a custom `endpoint` gets the bucket as a host name prefix (`assets.nyc3.digitaloceanspaces.com`,
what Spaces and R2 document) and plain AWS lets botocore choose.

Credentials are the `key`/`secret` (and `token`) options or, with neither, AWS's standard chain
(environment, the `~/.aws` profile named by `profile`, instance and container roles, IRSA, SSO,
refreshing STS credentials). Credentials never appear in the repr, in an error or in a log line.
aiobotocore pins an exact botocore version: a project that also installs boto3 resolves the clash by
installing a matching `aiobotocore[boto3]`.

One client per event loop: made on first use, and rebuilt when the disk is used from another running
loop (a worker's `asyncio.run`, a test), like the mail HTTP transports. The dropped client's
connections die with their loop and are not awaited from this one. `close()` closes the client for
good: any later use is a RuntimeError saying the disk was closed, so no client is made (and left
open) behind the caller's back.

Objects are stored under the cleaned path as their key. A put is atomic per object (a single
`PutObject`, or a multipart upload that completes atomically), so a failed put leaves the previous
object in place. A stream over 8 MiB is sent as a multipart upload in 8 MiB parts that is aborted on
any failure, cancellation included; a process that dies mid-upload leaves parts behind, so give the
bucket a lifecycle rule that aborts incomplete multipart uploads (a few days is plenty). The 10,000
part limit caps a streamed object at about 80 GB.

A file stored without a content type is sent as `binary/octet-stream` (what S3 itself assumes), and
reads back as no content type; a file stored with that exact type reads back the same way.

A copy is one `CopyObject` inside the bucket, always on the condition that the source still has the
ETag its `HeadObject` gave (`x-amz-copy-source-if-match`), so the size, the type and the bytes are of
one object. It sends the content type and nothing else (`MetadataDirective=REPLACE`): no header an
uploader stored reaches the copy. ACL and encryption are left to the bucket, as for a put. Before the
first copy the disk asks for one whose condition cannot hold, to a scratch key ending in `.bast-tmp`:
a server that makes that copy ignores conditions, and the disk refuses to copy on it. One copy takes
at most 5 GB. A copy asked for without a version starts again when the source is replaced under it.
A version is the ETag, the last-modified time (in whole seconds, as S3 gives it) and the content type.

Download links are presigned `GetObject` URLs. They override the response headers the way the local
disk's links do, and sign every one so a holder of an upload link cannot choose them:
`ResponseContentType` is the stored type normalised by `bast.storage.headers.response_content_type`
when it is on the inline allowlist and `application/octet-stream` otherwise, `ResponseContentDisposition`
is `attachment` (with the RFC 6266 filename, or the key's last segment when none is given) unless the
type is inline-safe and no filename is given (then `inline`), `ResponseCacheControl` is `private, no-store` and `ResponseContentEncoding` is `identity`. S3
cannot add `X-Content-Type-Options: nosniff` to such a response; the forced safe type and the
attachment disposition are what keep a stored HTML or SVG file from running on your origin.

Upload links enforce the size at the provider. By default (`presigned_post=True`) an upload link is
a presigned POST whose signed policy allows 1 to `max_bytes` bytes, exactly the content type and
exactly the key (and exactly the ACL, when the `acl` option is set); the client sends a form with
the link's `fields` and the file last. A provider without POST Object (Cloudflare R2) takes
`presigned_post=False`: `upload_link` then needs the file's exact `size` (at most `max_bytes`) and
signs a `PutObject` URL with that `Content-Length`, the content type and the ACL (sent as the
`x-amz-acl` header in `UploadLink.headers`). `acl` (unset by default) is a canned ACL every upload
link signs: set `private` on Spaces, leave it unset on AWS (with Object Ownership set to bucket
owner enforced, ACLs are refused) and R2 (no ACLs).

`public_endpoint` is the address links point at, when whoever follows them reaches the server
differently from the app (a browser on the host and `http://localhost:8333`, the app inside a
Compose network and `http://s3:8333`). Links are signed for it; every other request goes to `endpoint`.
Plain http to a host other than this machine is refused for both unless `allow_http=True`, which
`bast.storage.disks` sets only for STORAGE_ALLOW_HTTP_ENDPOINT (itself refused without DEBUG). It is
honoured only while the process settings (`get_settings()`) have DEBUG on, so a disk built directly
cannot opt in on a production server either.

Links carry their signature in the query string: treat them as secrets (access logs record them) and
keep lifetimes short.

Errors name only the storage path: a missing object is `FileNotFoundError`, a refusal by the
provider (403, bad credentials) `PermissionError`, and everything else (throttling, 5xx, a missing
bucket, a connection failure or timeout) `OSError`. The provider's own message, URLs and keys are
never included, and the provider's exception is not chained.
"""

import asyncio
import contextlib
import errno
import functools
import importlib
import logging
import math
import re
import secrets
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from bast.errors import ConfigurationError
from bast._net import endpoint_allowed, endpoint_refusal, is_safe_endpoint
from bast.storage.base import (
    DEFAULT_LINK_LIFETIME,
    FileChanged,
    FileInfo,
    StoredFile,
    UploadLink,
    check_content_type,
    check_filename,
    check_link_lifetime,
    check_max_bytes,
    file_changed,
    type_tag,
)
from bast.storage.paths import MAX_PATH_BYTES, RESERVED_SUFFIX, clean_copy, clean_path
from bast.storage.headers import attachment, response_content_type, served_inline

logger = logging.getLogger("bast.storage")

PART_SIZE: Final = 8 * 1024 * 1024
"""Streams larger than this are sent as a multipart upload in parts of this size (S3's minimum is 5 MiB)."""
_UNTYPED: Final = "binary/octet-stream"
MAX_COPY_BYTES: Final = 5 * 1024**3
"""The largest object one `CopyObject` takes (S3's limit)."""
COPY_TRIES: Final = 5
"""How often a copy without a version starts again, while its source keeps being replaced."""
SCRATCH_DELETE_TIMEOUT: Final = 5.0
"""Seconds to wait for a scratch file to be deleted: a cancelled copy waits for it too."""
_NO_ETAG: Final = '"' + "0" * 32 + '"'
"""A well-formed ETag no object has: a copy on this condition must be refused."""
CANNED_ACLS: Final = frozenset(
    {
        "private", "public-read", "public-read-write", "authenticated-read", "aws-exec-read",
        "bucket-owner-read", "bucket-owner-full-control",
    }
)
"""The ACLs the `acl` option may name (S3's canned ACLs)."""
_CODE: Final = re.compile(r"[A-Za-z0-9_.]{1,64}")
_MISSING_CODES: Final = frozenset({"NoSuchKey", "404", "NotFound"})
_DENIED_CODES: Final = frozenset(
    {
        "AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "InvalidToken",
        "AllAccessDisabled", "AccountProblem", "InvalidSecurity", "TokenRefreshRequired",
    }
)


def _require_aiobotocore() -> Any:
    try:
        return importlib.import_module("aiobotocore.session")
    except ImportError:
        raise ConfigurationError("the s3 disk needs bast[s3]: pip install 'bast[s3]'") from None


def _create_client(
    *,
    region: str | None,
    endpoint: str | None,
    key: str | None,
    secret: str | None,
    token: str | None,
    path_style: bool,
    profile: str | None,
    timeout: float,
) -> Any:
    """An aiobotocore client context manager for these settings (no key: AWS's credential chain)."""
    session: Any = _require_aiobotocore().get_session()
    if profile:
        session.set_config_variable("profile", profile)
    config_module: Any = importlib.import_module("aiobotocore.config")
    config: Any = config_module.AioConfig(
        connect_timeout=timeout,
        read_timeout=timeout,
        retries={"max_attempts": 3, "mode": "standard"},
        signature_version="s3v4",
        s3={"addressing_style": "path" if path_style else "virtual" if endpoint else "auto"},
        # AWS now adds CRC checksums by default; R2, Spaces and older MinIO reject them.
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    return session.create_client(
        "s3",
        region_name=region,
        endpoint_url=endpoint,
        aws_access_key_id=key,
        aws_secret_access_key=secret,
        aws_session_token=token,
        config=config,
    )


@functools.cache
def _failure_types() -> tuple[type[BaseException], ...]:
    """What a call can raise that is translated: botocore's errors, the HTTP libraries' and OSError."""
    types: list[type[BaseException]] = [OSError]
    types.append(importlib.import_module("botocore.exceptions").BotoCoreError)
    types.append(importlib.import_module("botocore.exceptions").ClientError)
    for module, name in (("aiohttp", "ClientError"), ("httpx", "HTTPError")):
        with contextlib.suppress(ImportError):
            types.append(getattr(importlib.import_module(module), name))
    return tuple(types)


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _translate(error: BaseException, path: str) -> OSError:
    """The error to raise for a failed call: names `path` and a short code, nothing else."""
    code: str | None = None
    status: int | None = None
    response: Any = getattr(error, "response", None)
    if isinstance(response, dict):
        details: Any = response.get("Error")  # type: ignore[reportUnknownMemberType]
        if isinstance(details, dict):
            code = _token(details.get("Code"))  # type: ignore[reportUnknownMemberType]
        metadata: Any = response.get("ResponseMetadata")  # type: ignore[reportUnknownMemberType]
        if isinstance(metadata, dict):
            raw: Any = metadata.get("HTTPStatusCode")  # type: ignore[reportUnknownMemberType]
            status = raw if isinstance(raw, int) else None
    if code == "PreconditionFailed" or status == 412:
        return file_changed(path)
    if code == "NotImplemented" or status == 501:
        return _unsupported("the storage server does not support this request (NotImplemented)", path)
    if code in _MISSING_CODES or (status == 404 and code != "NoSuchBucket" and code != "NoSuchUpload"):
        return FileNotFoundError(errno.ENOENT, "No such file or directory", path)
    if code in _DENIED_CODES or status in (401, 403) or type(error).__name__ == "NoCredentialsError":
        reason = code or ("no credentials" if type(error).__name__ == "NoCredentialsError" else "denied")
        return PermissionError(errno.EACCES, f"Permission denied by the storage provider ({reason})", path)
    reason = code or _token(type(error).__name__) or "error"
    if status is not None:
        reason = f"{reason}, {status}"
    return OSError(errno.EIO, f"storage request failed ({reason})", path)


def _unsupported(message: str, path: str) -> OSError:
    return OSError(errno.ENOTSUP, message, path)


def _version(response: dict[str, Any], path: str) -> str:
    """The version of the object a `HeadObject` or `GetObject` answered for: its ETag, time
    and content type. Not the ETag alone: it is usually an MD5, which two different files can share."""
    etag, modified = response.get("ETag"), response.get("LastModified")
    if not isinstance(etag, str) or not etag or not isinstance(modified, datetime):
        raise _unsupported("the storage server sent no ETag or Last-Modified, so the file has no version", path)
    return f"{etag.strip('"')}-{int(modified.timestamp())}-{type_tag(_stored_type(response))}"


async def _close_body(body: Any) -> None:
    with contextlib.suppress(Exception):
        closer = getattr(body, "aclose", None) or body.close
        outcome = closer()
        if hasattr(outcome, "__await__"):
            await outcome


class S3Disk:
    """A bucket on an S3-compatible service (see the module docstring)."""

    def __init__(
        self,
        name: str,
        *,
        bucket: str,
        region: str | None = None,
        key: str | None = None,
        secret: str | None = None,
        token: str | None = None,
        endpoint: str | None = None,
        path_style: bool = False,
        profile: str | None = None,
        timeout: float = 30.0,
        acl: str | None = None,
        presigned_post: bool = True,
        public_endpoint: str | None = None,
        allow_http: bool = False,
    ) -> None:
        _require_aiobotocore()
        if not bucket:
            raise ConfigurationError(f"The s3 disk {name!r} needs a bucket")
        if (key is None) != (secret is None) or (token is not None and key is None):
            raise ConfigurationError(
                f"The s3 disk {name!r} needs both a key and a secret (or neither, to use AWS's credential chain)"
            )
        if allow_http:
            from bast.settings import get_settings

            allow_http = get_settings().debug
        plain_http = False
        for option, url in (("endpoint", endpoint), ("public_endpoint", public_endpoint)):
            if url is None:
                continue
            if not endpoint_allowed(url, allow_http=allow_http):
                raise ConfigurationError(endpoint_refusal(f"The option {option!r} of s3 disk {name!r}", allow_http=allow_http))
            plain_http = plain_http or not is_safe_endpoint(url)
        if plain_http:
            logger.warning(
                "The s3 disk %r uses a plain-http endpoint (STORAGE_ALLOW_HTTP_ENDPOINT, development only): "
                "its traffic is not encrypted",
                name,
            )
        if not timeout > 0:
            raise ConfigurationError(f"The option 'timeout' of s3 disk {name!r} must be positive")
        if acl is not None and acl not in CANNED_ACLS:
            raise ConfigurationError(
                f"The option 'acl' of s3 disk {name!r} must be a canned ACL ({', '.join(sorted(CANNED_ACLS))}); "
                "'private' on Spaces, or leave it unset"
            )
        self.name = name
        self._bucket = bucket
        self._acl = acl
        self._presigned_post = presigned_post
        self._public_endpoint = public_endpoint
        self._settings: dict[str, Any] = {
            "region": region, "endpoint": endpoint, "key": key, "secret": secret, "token": token,
            "path_style": path_style, "profile": profile, "timeout": timeout,
        }
        self._client: Any = None
        self._context: Any = None
        self._link_client: Any = None  # presigns for `public_endpoint`; never makes a request
        self._link_context: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock: asyncio.Lock | None = None
        self._closed = False
        self._checks_conditions: bool | None = None  # whether the server honours them on a copy; None: not known yet

    def __repr__(self) -> str:
        return f"S3Disk(name={self.name!r}, bucket={self._bucket!r})"

    # client

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError(
                f"the s3 disk {self.name!r} has been closed: close a disk only after every use of it has finished"
            )

    async def _client_for_this_loop(self) -> Any:
        self._check_open()
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._client = self._context = self._link_client = self._link_context = None  # another loop's connections are not ours to use
            self._lock = asyncio.Lock()
            self._loop = loop
        assert self._lock is not None
        async with self._lock:
            self._check_open()  # closed while this call waited for the lock
            if self._client is None:
                failure: str | None = None
                context: Any = None
                client: Any = None
                try:
                    context = _create_client(**self._settings)
                    client = await context.__aenter__()
                except _failure_types() as error:
                    failure = type(error).__name__
                if failure is not None:
                    raise ConfigurationError(f"The s3 disk {self.name!r} could not be set up ({failure})")
                self._context, self._client = context, client
            return self._client

    async def _link_client_for_this_loop(self) -> Any:
        """The client that signs links: the one that serves requests, or (with a `public_endpoint`) one for that address."""
        client = await self._client_for_this_loop()
        if self._public_endpoint is None:
            return client
        assert self._lock is not None
        async with self._lock:
            self._check_open()
            if self._link_client is None:
                failure: str | None = None
                context: Any = None
                link_client: Any = None
                try:
                    link_settings: dict[str, Any] = {**self._settings, "endpoint": self._public_endpoint}
                    context = _create_client(**link_settings)
                    link_client = await context.__aenter__()
                except _failure_types() as error:
                    failure = type(error).__name__
                if failure is not None:
                    raise ConfigurationError(f"The s3 disk {self.name!r} could not be set up ({failure})")
                self._link_context, self._link_client = context, link_client
            return self._link_client

    async def close(self) -> None:
        """Close the client; from then on every use is a RuntimeError (no client is made again)."""
        self._closed = True
        if self._loop is not asyncio.get_running_loop() or self._lock is None:
            self._client = self._context = self._link_client = self._link_context = None  # its loop is not this one (and may be closed)
            return
        async with self._lock:  # not while a client is being made
            contexts = [self._context, self._link_context]
            self._client = self._context = self._link_client = self._link_context = None
            for context in contexts:
                if context is not None:
                    with contextlib.suppress(Exception):
                        await context.__aexit__(None, None, None)

    async def _run[T](
        self, path: str, work: Callable[[Any], Awaitable[T]], *, links: bool = False, target: str | None = None
    ) -> T:
        """Run `work(client)`; a failure is re-raised as `_translate` makes it, outside the `except`
        block so the provider's exception (which can hold URLs) is neither chained nor in the context.
        `links` runs it on the client that signs links (see `public_endpoint`). A copy gives its `target`
        too, which any failure but a missing or changed source names."""
        client = await (self._link_client_for_this_loop() if links else self._client_for_this_loop())
        failure: OSError | None = None
        try:
            return await work(client)
        except _failure_types() as error:
            failure = _translate(error, path)
            if target is not None and not isinstance(failure, FileNotFoundError | FileChanged):
                failure = _translate(error, target)
        raise failure

    # files

    async def put(
        self, path: str, data: bytes | AsyncIterable[bytes], *, content_type: str | None = None
    ) -> StoredFile:
        key = clean_path(path)
        if content_type is not None:
            check_content_type(content_type)
        stored_type = content_type or _UNTYPED
        if isinstance(data, (bytes, bytearray, memoryview)):
            body = bytes(data)
            await self._put_object(key, body, stored_type)
            size = len(body)
        else:
            size = await self._put_stream(key, data, stored_type)
        return StoredFile(disk=self.name, path=key, size=size, content_type=content_type)

    async def _put_object(self, key: str, body: bytes, content_type: str) -> None:
        await self._run(
            key,
            lambda client: client.put_object(Bucket=self._bucket, Key=key, Body=body, ContentType=content_type),
        )

    async def _put_stream(self, key: str, stream: AsyncIterable[bytes], content_type: str) -> int:
        buffer = bytearray()
        size = 0
        upload_id: str | None = None
        parts: list[dict[str, Any]] = []
        try:
            async for chunk in stream:
                buffer += chunk
                size += len(chunk)
                if upload_id is None and len(buffer) <= PART_SIZE:
                    continue
                if upload_id is None:
                    upload_id = await self._start_multipart(key, content_type)
                while len(buffer) >= PART_SIZE:
                    parts.append(await self._upload_part(key, upload_id, len(parts) + 1, bytes(buffer[:PART_SIZE])))
                    del buffer[:PART_SIZE]
            if upload_id is None:
                await self._put_object(key, bytes(buffer), content_type)
                return size
            if buffer:
                parts.append(await self._upload_part(key, upload_id, len(parts) + 1, bytes(buffer)))
            await self._run(
                key,
                lambda client: client.complete_multipart_upload(
                    Bucket=self._bucket, Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts}
                ),
            )
        except BaseException:
            if upload_id is not None:
                await self._abort(key, upload_id)
            raise
        return size

    async def _start_multipart(self, key: str, content_type: str) -> str:
        response = await self._run(
            key,
            lambda client: client.create_multipart_upload(Bucket=self._bucket, Key=key, ContentType=content_type),
        )
        return str(response["UploadId"])

    async def _upload_part(self, key: str, upload_id: str, number: int, body: bytes) -> dict[str, Any]:
        response = await self._run(
            key,
            lambda client: client.upload_part(
                Bucket=self._bucket, Key=key, UploadId=upload_id, PartNumber=number, Body=body
            ),
        )
        return {"ETag": response["ETag"], "PartNumber": number}

    async def _abort(self, key: str, upload_id: str) -> None:
        try:
            await self._run(
                key,
                lambda client: client.abort_multipart_upload(Bucket=self._bucket, Key=key, UploadId=upload_id),
            )
        except Exception:
            logger.warning("could not abort a multipart upload for %s; a bucket lifecycle rule will clean it", key)

    async def copy(
        self, source: str, target: str, *, version: str | None = None, content_type: str | None = None
    ) -> StoredFile:
        """See `Disk.copy`, and the module docstring for how. `ValueError` over 5 GB. Cancelling cannot
        stop a copy the server has already accepted: the target may still appear, whole."""
        origin, key = clean_copy(source, target)
        if content_type is not None:
            check_content_type(content_type)
        for left in reversed(range(COPY_TRIES)):
            head = await self._head_to_copy(origin, version)
            if self._checks_conditions is not True:  # the disk's first copy: then look at the source again
                await self._require_conditions(origin, key)
                head = await self._head_to_copy(origin, version)
            kept = _stored_type(head) if content_type is None else content_type
            try:
                await self._copy_object(origin, key, head["ETag"], kept or _UNTYPED, target=key)
            except FileChanged:
                if version is not None or not left:
                    raise
                continue
            return StoredFile(disk=self.name, path=key, size=int(head["ContentLength"]), content_type=kept)
        raise AssertionError("unreachable")

    async def _head_to_copy(self, source: str, version: str | None) -> dict[str, Any]:
        """The source's `HeadObject`; `FileChanged` when it is not `version`, `ValueError` over 5 GB."""
        head = await self._head(source)
        current = _version(head, source)
        if version is not None and current != version:
            raise file_changed(source)
        if int(head["ContentLength"]) > MAX_COPY_BYTES:
            raise ValueError(
                "an S3 disk copies files of at most 5 GB; send a larger one through the app: "
                "put(target, stream(source, version=info.version), content_type=info.content_type)"
            )
        return head

    async def _copy_object(self, source: str, key: str, etag: str, content_type: str, *, target: str) -> None:
        """One `CopyObject` to `key`, on the condition that the source's ETag is `etag` (else
        `FileChanged`). A failed write names `target`, the path the caller asked for."""
        await self._run(
            source,
            lambda client: client.copy_object(
                Bucket=self._bucket,
                Key=key,
                CopySource={"Bucket": self._bucket, "Key": source},
                CopySourceIfMatch=etag,
                MetadataDirective="REPLACE",
                ContentType=content_type,
            ),
            target=target,
        )

    async def _require_conditions(self, source: str, target: str) -> None:
        """Refuse (`OSError`, ENOTSUP) a server that ignores the condition on a copy, found out by asking
        for a copy that must be refused. Only a clear answer is remembered; any other failure is raised."""
        leftover = ""
        if self._checks_conditions is None:
            beside = target.encode()[: MAX_PATH_BYTES - 32].decode(errors="ignore")  # so the key fits
            scratch = f"{beside}.{secrets.token_hex(8)}{RESERVED_SUFFIX}"
            try:
                await self._copy_object(source, scratch, _NO_ETAG, _UNTYPED, target=target)
            except FileChanged:
                self._checks_conditions = True
                return
            except (FileNotFoundError, PermissionError):  # refused: nothing was written
                raise
            except BaseException:  # no answer: the server may have made the copy all the same
                await self._discard(scratch)
                raise
            self._checks_conditions = False
            if not await self._discard(scratch):
                leftover = f"; its scratch file {scratch!r} could not be deleted, delete it by hand"
        if not self._checks_conditions:
            raise _unsupported(
                f"the storage server does not check conditions on a copy, so Bast will not copy on it{leftover}", target
            )

    async def _discard(self, scratch: str) -> bool:
        """Delete a scratch file that may be there; False, and a warning naming it, when that fails."""
        done = False
        try:
            async with asyncio.timeout(SCRATCH_DELETE_TIMEOUT):
                await self._delete_object(scratch)
            done = True
        except Exception:  # whatever it is, the caller's own error matters more
            pass
        finally:  # a cancelled delete too
            if not done:
                logger.warning("a scratch file of a copy may be left at %s: delete it by hand", scratch)
        return done

    async def read(self, path: str, *, version: str | None = None) -> bytes:
        key = clean_path(path)
        body = await self._get(key, version)
        try:
            return await self._run(key, lambda _client: body.read())
        finally:
            await _close_body(body)

    async def _get(self, key: str, version: str | None) -> Any:
        """The body of the object, not yet read; `FileChanged` when it is not the one `version` names.
        The version comes from the same answer as the bytes."""
        response = await self._run(key, lambda client: client.get_object(Bucket=self._bucket, Key=key))
        body = response["Body"]
        try:
            if version is not None and _version(response, key) != version:
                raise file_changed(key)
        except BaseException:
            await _close_body(body)
            raise
        return body

    async def stream(
        self, path: str, *, chunk_size: int = 65536, version: str | None = None
    ) -> AsyncIterator[bytes]:
        key = clean_path(path)
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        body = await self._get(key, version)
        failure: OSError | None = None
        try:
            async for chunk in body.iter_chunks(chunk_size):
                yield chunk
        except _failure_types() as error:
            failure = _translate(error, key)
        finally:
            await _close_body(body)
        if failure is not None:
            raise failure

    async def _head(self, key: str) -> dict[str, Any]:
        return await self._run(key, lambda client: client.head_object(Bucket=self._bucket, Key=key))

    async def exists(self, path: str) -> bool:
        key = clean_path(path)
        try:
            await self._head(key)
        except FileNotFoundError:
            return False
        return True

    async def size(self, path: str) -> int:
        return int((await self._head(clean_path(path)))["ContentLength"])

    async def info(self, path: str) -> FileInfo:
        key = clean_path(path)
        head = await self._head(key)
        return FileInfo(
            disk=self.name, path=key, size=int(head["ContentLength"]), content_type=_stored_type(head),
            version=_version(head, key),
        )

    async def delete(self, path: str) -> None:
        await self._delete_object(clean_path(path))

    async def _delete_object(self, key: str) -> None:
        await self._run(key, lambda client: client.delete_object(Bucket=self._bucket, Key=key))

    # links

    async def download_link(
        self, path: str, *, expires_in: timedelta = DEFAULT_LINK_LIFETIME, filename: str | None = None
    ) -> str:
        key = clean_path(path)
        check_link_lifetime(expires_in)
        if filename is not None:
            check_filename(filename)
        try:
            stored = _stored_type(await self._head(key))
        except FileNotFoundError:
            stored = None  # not uploaded yet: the safest defaults below
        served = response_content_type(stored)
        inline = served_inline(served)
        if not inline:
            served = "application/octet-stream"
        # Every header an uploader could have stored with the object is overridden by the link.
        params: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "ResponseContentType": served,
            "ResponseCacheControl": "private, no-store",
            "ResponseContentEncoding": "identity",
            "ResponseContentDisposition": (
                attachment(filename)
                if filename is not None
                else "inline" if inline else attachment(key.rsplit("/", 1)[-1])
            ),
        }
        url = await self._run(
            key,
            lambda client: client.generate_presigned_url(
                "get_object", Params=params, ExpiresIn=_seconds(expires_in)
            ),
            links=True,
        )
        return str(url)

    async def upload_link(
        self,
        path: str,
        *,
        expires_in: timedelta = DEFAULT_LINK_LIFETIME,
        content_type: str,
        max_bytes: int,
        size: int | None = None,
    ) -> UploadLink:
        key = clean_path(path)
        check_link_lifetime(expires_in)
        check_content_type(content_type)
        check_max_bytes(max_bytes, size)
        expires_at = datetime.now(UTC) + expires_in
        if self._presigned_post:
            return await self._post_link(key, expires_in, expires_at, content_type, max_bytes)
        if size is None:
            raise ValueError(
                f"disk {self.name!r} signs uploads as PUT (presigned_post=False): give the file's exact size (size=)"
            )
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key, "ContentType": content_type, "ContentLength": size}
        headers = {"Content-Type": content_type}
        if self._acl is not None:
            params["ACL"] = self._acl
            headers["x-amz-acl"] = self._acl
        url = await self._run(
            key,
            lambda client: client.generate_presigned_url("put_object", Params=params, ExpiresIn=_seconds(expires_in)),
            links=True,
        )
        return UploadLink(url=str(url), method="PUT", headers=headers, fields={}, expires_at=expires_at)

    async def _post_link(
        self, key: str, expires_in: timedelta, expires_at: datetime, content_type: str, max_bytes: int
    ) -> UploadLink:
        """A presigned POST whose policy holds the size to 1..`max_bytes`, the type and the key
        exactly (and the ACL, when set): the provider refuses any other upload."""
        fields = {"Content-Type": content_type}
        conditions: list[Any] = [["content-length-range", 1, max_bytes], {"Content-Type": content_type}]
        if self._acl is not None:
            fields["acl"] = self._acl
            conditions.append({"acl": self._acl})
        signed = await self._run(
            key,
            lambda client: client.generate_presigned_post(
                Bucket=self._bucket, Key=key, Fields=dict(fields), Conditions=conditions, ExpiresIn=_seconds(expires_in)
            ),
            links=True,
        )
        return UploadLink(
            url=str(signed["url"]),
            method="POST",
            headers={},
            fields={str(name): str(value) for name, value in signed["fields"].items()},
            expires_at=expires_at,
        )


def _seconds(expires_in: timedelta) -> int:
    return math.ceil(expires_in.total_seconds())


def _stored_type(head: dict[str, Any]) -> str | None:
    content_type = head.get("ContentType")
    return content_type if isinstance(content_type, str) and content_type != _UNTYPED else None
