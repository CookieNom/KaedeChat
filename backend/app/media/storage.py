from __future__ import annotations

import asyncio
import hashlib
import hmac
import secrets
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

import httpx

from app.core.capacity import provider_full
from app.core.settings import Settings, StorageSettings, valid_url_host

S3_SERVICE = "s3"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class StorageError(RuntimeError):
    """An object store operation failed without exposing credentials or response bodies."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


def _normalized_url_origin(value: str, *, allow_http: bool) -> tuple[str, str, int | None]:
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("media capability contains an invalid port") from exc
    allowed_schemes = {"http", "https"} if allow_http else {"https"}
    if (
        parsed.scheme not in allowed_schemes
        or not valid_url_host(parsed.hostname)
        or parsed.username is not None
        or parsed.password is not None
        or bool(parsed.fragment)
    ):
        raise ValueError("media capability contains an unsafe URL")
    if (parsed.scheme, port) in {("https", 443), ("http", 80)}:
        port = None
    return parsed.scheme, cast(str, parsed.hostname), port


def media_url_origin(value: str, *, allow_http: bool = False) -> str:
    """Return the canonical exact origin of one trusted presigned media URL."""

    scheme, host, port = _normalized_url_origin(value, allow_http=allow_http)
    rendered_host = f"[{host}]" if ":" in host else host
    return f"{scheme}://{rendered_host}{f':{port}' if port is not None else ''}"


def validate_media_url_origin(
    value: str,
    media_origin: str,
    *,
    allow_http: bool = False,
) -> None:
    """Require a capability URL to remain on its canonical signed origin."""

    parsed_origin = urlsplit(media_origin)
    if (
        parsed_origin.path not in {"", "/"}
        or bool(parsed_origin.query)
        or bool(parsed_origin.fragment)
        or media_url_origin(media_origin, allow_http=allow_http) != media_origin.rstrip("/")
        or _normalized_url_origin(value, allow_http=allow_http)
        != _normalized_url_origin(media_origin, allow_http=allow_http)
    ):
        raise ValueError("media capability URL escaped its signed origin")


def _retryable_status(status_code: int) -> bool:
    return status_code in {408, 429} or status_code >= 500


@dataclass(frozen=True)
class ObjectMetadata:
    size: int
    content_type: str
    etag: str | None


@dataclass
class ObjectStream:
    """One bounded object-store response closed when iteration is cancelled."""

    client: httpx.AsyncClient
    response: httpx.Response
    max_bytes: int
    size: int | None

    async def chunks(self) -> AsyncGenerator[bytes, None]:
        received = 0
        try:
            async for chunk in self.response.aiter_raw():
                received += len(chunk)
                if received > self.max_bytes:
                    raise StorageError("object exceeds the configured size limit")
                yield chunk
            if self.size is not None and received != self.size:
                raise StorageError("object store returned an incomplete object")
        finally:
            await self.response.aclose()
            await self.client.aclose()


@dataclass(frozen=True)
class _Target:
    url: str
    host: str
    path: str


def _target(endpoint: str, bucket: str, key: str, addressing_style: str) -> _Target:
    parsed = urlsplit(endpoint)
    if parsed.hostname is None:
        raise StorageError("object storage endpoint has no host")
    if addressing_style == "virtual":
        host = f"{bucket}.{parsed.hostname.lower()}"
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        path = f"/{quote(key, safe='/-_.~')}"
    else:
        host = parsed.netloc.lower()
        path = f"/{quote(bucket, safe='-_.~')}/{quote(key, safe='/-_.~')}"
    return _Target(url=f"{parsed.scheme}://{host}{path}", host=host, path=path)


def _query(values: dict[str, str]) -> str:
    return "&".join(
        f"{quote(key, safe='-_.~')}={quote(value, safe='-_.~')}"
        for key, value in sorted(values.items())
    )


def _signing_key(secret: str, date: str, region: str) -> bytes:
    date_key = hmac.new(f"AWS4{secret}".encode(), date.encode(), hashlib.sha256).digest()
    region_key = hmac.new(date_key, region.encode(), hashlib.sha256).digest()
    service_key = hmac.new(region_key, S3_SERVICE.encode(), hashlib.sha256).digest()
    return hmac.new(service_key, b"aws4_request", hashlib.sha256).digest()


class S3Storage:
    """Small async SigV4 client for Garage and external S3-compatible stores.

    Keeping signing in-tree avoids sharing privileged object-store credentials with
    browsers. Browsers receive narrowly scoped, short-lived presigned URLs only.
    """

    def __init__(self, settings: StorageSettings) -> None:
        if settings.media_s3_access_key is None or settings.media_s3_secret_key is None:
            raise StorageError("media object storage credentials are not configured")
        self.endpoint = settings.media_s3_endpoint
        if settings.media_public_base_url is None:
            raise StorageError("media public object storage origin is not configured")
        self.public_endpoint = settings.media_public_base_url
        self.access_key = settings.media_s3_access_key.get_secret_value()
        self.secret_key = settings.media_s3_secret_key.get_secret_value()
        self.session_token = (
            settings.media_s3_session_token.get_secret_value()
            if settings.media_s3_session_token is not None
            else None
        )
        self.region = settings.media_s3_region
        self.addressing_style = settings.media_s3_addressing_style
        self.storage_backend = settings.media_storage_backend
        self._capacity_settings = settings if isinstance(settings, Settings) else None

    async def _check_put(self, bucket: str, response: httpx.Response) -> None:
        if response.status_code in {200, 201, 204}:
            return
        settings = self._capacity_settings
        error = response.content[:4096]
        if settings and (
            response.status_code == 507
            # Garage reports bucket limits as AccessDenied. Evicting remote
            # objects cannot free quota in a separate local upload bucket.
            or (
                bucket == settings.media_remote_cache_bucket
                and response.status_code == 403
                and b"<Code>AccessDenied</Code>" in error
                and (
                    b"<Message>Forbidden: Object quota is reached," in error
                    or b"<Message>Forbidden: Bucket size quota is reached," in error
                )
            )
            or any(
                token in error
                for token in (
                    b"<Code>QuotaExceeded</Code>",
                    b"<Code>StorageQuotaExceeded</Code>",
                    b"<Code>InsufficientStorage</Code>",
                    b"<Code>MaxStorageExceeded</Code>",
                )
            )
        ):
            await provider_full(settings)
        raise StorageError(f"object PUT failed with status {response.status_code}")

    def presign(
        self,
        method: Literal["GET", "PUT"],
        bucket: str,
        key: str,
        *,
        expires: int,
        now: datetime | None = None,
        download_name: str | None = None,
        content_length: int | None = None,
        content_type: str | None = None,
    ) -> str:
        if key.startswith("evidence/"):
            raise StorageError("preserved evidence cannot use public storage capabilities")
        if not 1 <= expires <= 604_800:
            raise ValueError("presigned URL expiry must be between 1 second and 7 days")
        current = (now or datetime.now(UTC)).astimezone(UTC)
        timestamp = current.strftime("%Y%m%dT%H%M%SZ")
        date = current.strftime("%Y%m%d")
        scope = f"{date}/{self.region}/{S3_SERVICE}/aws4_request"
        target = _target(self.public_endpoint, bucket, key, self.addressing_style)
        signed_header_values = {"host": target.host}
        if content_length is not None:
            if method != "PUT" or content_length < 0:
                raise ValueError("content length can only constrain a PUT")
            signed_header_values["content-length"] = str(content_length)
        if content_type is not None:
            if method != "PUT" or not content_type or "\n" in content_type or "\r" in content_type:
                raise ValueError("content type can only constrain a PUT")
            signed_header_values["content-type"] = content_type
        signed_headers = ";".join(sorted(signed_header_values))
        values = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{self.access_key}/{scope}",
            "X-Amz-Date": timestamp,
            "X-Amz-Expires": str(expires),
            "X-Amz-SignedHeaders": signed_headers,
        }
        if self.session_token is not None:
            values["X-Amz-Security-Token"] = self.session_token
        if download_name is not None:
            safe_name = download_name.replace('"', "").replace("\r", "").replace("\n", "")
            values["response-content-disposition"] = f'attachment; filename="{safe_name}"'
        canonical_query = _query(values)
        canonical_headers = "".join(
            f"{name}:{signed_header_values[name]}\n" for name in sorted(signed_header_values)
        )
        canonical_request = "\n".join(
            [
                method,
                target.path,
                canonical_query,
                canonical_headers,
                signed_headers,
                "UNSIGNED-PAYLOAD",
            ]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                timestamp,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        values["X-Amz-Signature"] = hmac.new(
            _signing_key(self.secret_key, date, self.region),
            string_to_sign.encode(),
            hashlib.sha256,
        ).hexdigest()
        return f"{target.url}?{_query(values)}"

    def _headers_for_hash(
        self,
        method: str,
        target: _Target,
        payload_hash: str,
        query: str = "",
        *,
        metadata: dict[str, str] | None = None,
    ) -> dict[str, str]:
        current = datetime.now(UTC)
        timestamp = current.strftime("%Y%m%dT%H%M%SZ")
        date = current.strftime("%Y%m%d")
        scope = f"{date}/{self.region}/{S3_SERVICE}/aws4_request"
        signed_header_values = {
            "host": target.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": timestamp,
        }
        if metadata:
            if any(not key.startswith("x-amz-meta-") for key in metadata):
                raise StorageError("invalid object metadata")
            signed_header_values.update(metadata)
        if self.session_token is not None:
            signed_header_values["x-amz-security-token"] = self.session_token
        signed_headers = ";".join(sorted(signed_header_values))
        canonical_headers = "".join(
            f"{name}:{signed_header_values[name]}\n" for name in sorted(signed_header_values)
        )
        canonical_request = "\n".join(
            [method, target.path, query, canonical_headers, signed_headers, payload_hash]
        )
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                timestamp,
                scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        signature = hmac.new(
            _signing_key(self.secret_key, date, self.region),
            string_to_sign.encode(),
            hashlib.sha256,
        ).hexdigest()
        headers = {
            "Authorization": (
                f"AWS4-HMAC-SHA256 Credential={self.access_key}/{scope},"
                f"SignedHeaders={signed_headers},Signature={signature}"
            ),
            "X-Amz-Content-Sha256": payload_hash,
            "X-Amz-Date": timestamp,
        }
        if metadata:
            headers.update(metadata)
        if self.session_token is not None:
            headers["X-Amz-Security-Token"] = self.session_token
        return headers

    def _headers(self, method: str, target: _Target, body: bytes) -> dict[str, str]:
        return self._headers_for_hash(method, target, hashlib.sha256(body).hexdigest())

    async def _read_response(
        self,
        client: httpx.AsyncClient,
        method: Literal["HEAD", "GET"],
        target: _Target,
        byte_range: tuple[int, int] | None = None,
    ) -> httpx.Response:
        # Leave time for another endpoint if a failed Garage peer stalls.
        # Only retry before returning headers. A caller may already have
        # forwarded part of a stream when a later read fails.
        budget = 10 if method == "HEAD" else 30
        try:
            async with asyncio.timeout(budget):
                attempt = 0
                while True:
                    headers = self._headers(method, target, b"")
                    headers["Accept-Encoding"] = "identity"
                    # Reconnect so a service IP can route the next try to another replica.
                    headers["Connection"] = "close"
                    if byte_range is not None:
                        headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
                    request = client.build_request(method, target.url, headers=headers)
                    try:
                        async with asyncio.timeout(budget / 5 if attempt < 2 else None):
                            response = await client.send(request, stream=method == "GET")
                    except (
                        TimeoutError,
                        httpx.TimeoutException,
                        httpx.NetworkError,
                        httpx.RemoteProtocolError,
                    ):
                        if attempt == 2:
                            raise
                    else:
                        if (
                            response.status_code not in {408, 429, 500, 502, 503, 504}
                            or "Retry-After" in response.headers
                            or attempt == 2
                        ):
                            return response
                        await response.aclose()
                    await asyncio.sleep(0.2 * 3**attempt + secrets.randbelow(100) / 1000)
                    attempt += 1
        except (TimeoutError, httpx.HTTPError) as exc:
            raise StorageError(f"object {method} request failed", retryable=True) from exc

    async def head(self, bucket: str, key: str) -> ObjectMetadata:
        target = _target(self.endpoint, bucket, key, self.addressing_style)
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            response = await self._read_response(client, "HEAD", target)
        if response.status_code == 404:
            raise StorageError("object does not exist")
        if response.status_code != 200:
            raise StorageError(
                f"object HEAD failed with status {response.status_code}",
                retryable=_retryable_status(response.status_code),
            )
        try:
            size = int(response.headers["Content-Length"])
        except (KeyError, ValueError) as exc:
            raise StorageError("object store returned invalid metadata") from exc
        if size < 0:
            raise StorageError("object store returned invalid metadata")
        return ObjectMetadata(
            size=size,
            content_type=response.headers.get("Content-Type", "application/octet-stream"),
            etag=response.headers.get("ETag"),
        )

    async def ensure_bucket(self, bucket: str, *, create_if_missing: bool = True) -> None:
        """Verify a bucket and optionally create it without weakening access errors."""

        target = _target(self.endpoint, bucket, "", self.addressing_style)
        try:
            async with httpx.AsyncClient(
                timeout=10, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.head(target.url, headers=self._headers("HEAD", target, b""))
                if response.status_code == 200:
                    return
                if response.status_code != 404:
                    raise StorageError(
                        f"bucket HEAD failed with status {response.status_code}",
                        retryable=_retryable_status(response.status_code),
                    )
                if not create_if_missing:
                    raise StorageError(f"required bucket {bucket!r} does not exist")
                body = b""
                if self.storage_backend == "s3" and self.region != "us-east-1":
                    body = (
                        "<CreateBucketConfiguration "
                        'xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                        f"<LocationConstraint>{self.region}</LocationConstraint>"
                        "</CreateBucketConfiguration>"
                    ).encode()
                headers = self._headers("PUT", target, body)
                if body:
                    headers["Content-Type"] = "application/xml"
                response = await client.put(target.url, headers=headers, content=body)
                # A concurrent initializer can legitimately win after our HEAD.
                if response.status_code == 409:
                    response = await client.head(
                        target.url, headers=self._headers("HEAD", target, b"")
                    )
                    if response.status_code != 200:
                        raise StorageError(
                            "bucket creation conflicted but the bucket is not accessible",
                            retryable=_retryable_status(response.status_code),
                        )
                    return
        except httpx.HTTPError as exc:
            raise StorageError("bucket initialization request failed", retryable=True) from exc
        if response.status_code not in {200, 201, 204}:
            raise StorageError(
                f"bucket creation failed with status {response.status_code}",
                retryable=_retryable_status(response.status_code),
            )

    async def get(self, bucket: str, key: str, *, max_bytes: int) -> bytes:
        stream = await self.open_get(bucket, key, max_bytes=max_bytes)
        try:
            return b"".join([chunk async for chunk in stream.chunks()])
        except httpx.HTTPError as exc:
            raise StorageError("object GET request failed") from exc

    async def open_get(
        self,
        bucket: str,
        key: str,
        *,
        max_bytes: int,
        byte_range: tuple[int, int] | None = None,
    ) -> ObjectStream:
        """Open a bounded streaming GET without retaining the object in memory.

        ``byte_range`` holds the first and last byte. The store must return exactly that
        part, since a full object sent as a partial response would corrupt playback.
        """

        target = _target(self.endpoint, bucket, key, self.addressing_style)
        client = httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=10), follow_redirects=False, trust_env=False
        )
        response: httpx.Response | None = None
        try:
            response = await self._read_response(client, "GET", target, byte_range)
            if response.status_code != (200 if byte_range is None else 206):
                raise StorageError(
                    f"object GET failed with status {response.status_code}",
                    retryable=_retryable_status(response.status_code),
                )
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise StorageError("object store returned an encoded object")
            declared = response.headers.get("Content-Length")
            size: int | None = None
            if declared is not None:
                try:
                    size = int(declared)
                except ValueError as exc:
                    raise StorageError("object store returned invalid metadata") from exc
                if size < 0:
                    raise StorageError("object store returned invalid metadata")
                if size > max_bytes:
                    raise StorageError("object exceeds the configured size limit")
            if byte_range is not None:
                first, last = byte_range
                returned = response.headers.get("Content-Range", "")
                if not returned.startswith(f"bytes {first}-{last}/") or size != last - first + 1:
                    raise StorageError("object store returned a different range")
            return ObjectStream(client, response, max_bytes, size)
        except BaseException:
            with suppress(Exception):
                if response is not None:
                    await response.aclose()
            await client.aclose()
            raise

    async def put(self, bucket: str, key: str, body: bytes, content_type: str) -> None:
        target = _target(self.endpoint, bucket, key, self.addressing_style)
        headers = self._headers("PUT", target, body)
        headers["Content-Type"] = content_type
        try:
            async with httpx.AsyncClient(
                timeout=30, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.put(target.url, headers=headers, content=body)
        except httpx.HTTPError as exc:
            raise StorageError("object PUT request failed") from exc
        await self._check_put(bucket, response)

    async def put_file(
        self,
        bucket: str,
        key: str,
        path: Path,
        *,
        size: int,
        sha256: str,
        content_type: str,
    ) -> None:
        """Upload a previously hashed spool file without loading it into memory."""

        if size < 0 or len(sha256) != 64:
            raise StorageError("invalid file upload metadata")
        target = _target(self.endpoint, bucket, key, self.addressing_style)
        headers = self._headers_for_hash("PUT", target, sha256)
        headers.update({"Content-Type": content_type, "Content-Length": str(size)})

        async def body() -> AsyncIterator[bytes]:
            import anyio

            async with await anyio.open_file(path, "rb") as source:
                while chunk := await source.read(64 * 1024):
                    yield chunk

        try:
            async with httpx.AsyncClient(
                timeout=30, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.put(target.url, headers=headers, content=body())
        except httpx.HTTPError as exc:
            raise StorageError("object PUT request failed") from exc
        await self._check_put(bucket, response)

    async def delete(self, bucket: str, key: str) -> None:
        target = _target(self.endpoint, bucket, key, self.addressing_style)
        try:
            async with httpx.AsyncClient(
                timeout=10, follow_redirects=False, trust_env=False
            ) as client:
                response = await client.delete(
                    target.url, headers=self._headers("DELETE", target, b"")
                )
        except httpx.HTTPError as exc:
            raise StorageError("object DELETE request failed") from exc
        if response.status_code not in {200, 204, 404}:
            raise StorageError(f"object DELETE failed with status {response.status_code}")

    async def purge_verified(self, bucket: str, key: str) -> bool:
        """Remove ordinary media and retained versions; never purge the evidence prefix.

        Bounded passes leave unfinished work to the durable safety retry job.
        Delete markers stay in place until every data version has been removed.
        """
        if not key or key.startswith("evidence/"):
            raise StorageError("unsafe media removal key")
        target = _target(self.endpoint, bucket, key, self.addressing_style)
        root = _target(self.endpoint, bucket, "", self.addressing_style)
        try:
            async with httpx.AsyncClient(
                timeout=10, follow_redirects=False, trust_env=False
            ) as client:

                async def request(
                    method: str, destination: _Target, values: dict[str, str] | None = None
                ) -> httpx.Response:
                    query = _query(values or {})
                    url = destination.url + ("?" + query if query else "")
                    headers = self._headers_for_hash(method, destination, EMPTY_SHA256, query)
                    async with client.stream(method, url, headers=headers) as response:
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 2 * 1024 * 1024:
                                raise StorageError("removal response exceeded limit")
                        return httpx.Response(response.status_code, content=bytes(body))

                head = await request("HEAD", target)
                if head.status_code == 200:
                    deleted = await request("DELETE", target)
                    if deleted.status_code not in {200, 204, 404}:
                        raise StorageError("media removal failed")
                elif head.status_code != 404:
                    raise StorageError("media removal HEAD verification failed")
                if self.storage_backend != "garage":
                    versions: list[str] = []
                    markers: list[str] = []
                    params = {"versions": "", "prefix": key, "max-keys": "100"}
                    complete = False
                    for _ in range(10):
                        response = await request("GET", root, params)
                        if response.status_code != 200:
                            raise StorageError("media version listing failed")
                        try:
                            document = response.content.decode("utf-8")
                            if (
                                "<!DOCTYPE" in document.upper()
                                or "<!ENTITY" in document.upper()
                                or "\x00" in document
                            ):
                                raise StorageError("unsafe media version listing")
                            # UTF-8 only, bounded size, and DTD/entity declarations rejected above.
                            tree = ElementTree.fromstring(document)  # noqa: S314
                        except (UnicodeError, ElementTree.ParseError) as exc:
                            raise StorageError("invalid media version listing") from exc
                        ns = "{http://s3.amazonaws.com/doc/2006-03-01/}"
                        if tree.tag != ns + "ListVersionsResult":
                            raise StorageError("invalid media version listing")
                        for kind, output in (("Version", versions), ("DeleteMarker", markers)):
                            for item in tree.findall(ns + kind):
                                listed_key = item.findtext(ns + "Key")
                                version = item.findtext(ns + "VersionId")
                                if not listed_key or not version:
                                    raise StorageError("missing media version identity")
                                if listed_key == key:
                                    output.append(version)
                        truncated = tree.findtext(ns + "IsTruncated")
                        if truncated == "false":
                            complete = True
                            break
                        next_key = tree.findtext(ns + "NextKeyMarker")
                        next_version = tree.findtext(ns + "NextVersionIdMarker")
                        if truncated != "true" or not next_key or next_version is None:
                            raise StorageError("invalid media version pagination")
                        params = {
                            **params,
                            "key-marker": next_key,
                            "version-id-marker": next_version,
                        }
                    # Never remove a hiding marker while an older data version might remain.
                    pending = versions or (markers if complete else [])
                    for version in pending[:100]:
                        response = await request("DELETE", target, {"versionId": version})
                        if response.status_code not in {200, 204, 404}:
                            raise StorageError("media version removal failed")
                    if versions or markers or not complete:
                        return False  # A later pass independently verifies the empty listing.
                return (await request("HEAD", target)).status_code == 404
        except httpx.HTTPError as exc:
            raise StorageError("media removal request failed") from exc
