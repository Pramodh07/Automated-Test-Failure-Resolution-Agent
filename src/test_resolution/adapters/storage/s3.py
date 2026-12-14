"""S3-compatible object storage with SigV4 request signing.

This adapter writes content-addressed evidence objects to an approved bucket.
It has no bucket-administration, policy, lifecycle or ACL call: only
``PutObject``, ``GetObject``, ``HeadObject`` and ``DeleteObject`` are used.

Requests are signed with SigV4 over a bounded set of headers. Credentials never
appear in logs, errors or URLs. The endpoint must be HTTPS outside local/test so
a production deployment cannot silently send evidence over cleartext.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import quote, urlparse

import httpx2

from test_resolution.config.settings import Settings
from test_resolution.domain.errors import (
    EmptyArtifactError,
    InvalidArtifactReferenceError,
    ObjectStorageUnavailableError,
)

_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,510}$")
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _validate_key(key: str) -> str:
    if (
        not _KEY.fullmatch(key)
        or key.startswith(("/", "\\"))
        or "\\" in key
        or ".." in key.split("/")
        or key.endswith("/")
    ):
        msg = "storage key must be a safe relative path"
        raise InvalidArtifactReferenceError(msg)
    return key


def _sign(
    *,
    secret_key: str,
    access_key: str,
    region: str,
    method: str,
    canonical_uri: str,
    query: str = "",
    headers: dict[str, str],
    payload_hash: str,
    amz_date: str,
) -> str:
    """Return the SigV4 authorization header value."""

    datestamp = amz_date[:8]
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{name}:{headers[name]}\n" for name in sorted(headers))
    canonical_request = "\n".join(
        [method, canonical_uri, query, canonical_headers, signed_headers, payload_hash]
    )
    scope = f"{datestamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    def _hmac(key: bytes, message: str) -> bytes:
        return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()

    date_key = _hmac(f"AWS4{secret_key}".encode(), datestamp)
    region_key = _hmac(date_key, region)
    service_key = _hmac(region_key, "s3")
    signing_key = _hmac(service_key, "aws4_request")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return (
        f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )


class S3ArtifactStore:
    """Content-addressed S3 backend implementing the ``ArtifactStore`` port."""

    def __init__(
        self,
        *,
        settings: Settings,
        client: httpx2.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._endpoint = settings.s3_endpoint_url
        self._bucket = settings.s3_bucket
        self._region = settings.s3_region
        self._access_key = settings.s3_access_key_id.get_secret_value()
        self._secret_key = settings.s3_secret_access_key.get_secret_value()
        self._path_style = settings.s3_force_path_style
        self._client = client or httpx2.AsyncClient(timeout=settings.s3_timeout_seconds)
        self._clock = clock or (lambda: datetime.now(UTC))

    async def aclose(self) -> None:
        await self._client.aclose()

    def _url(self, key: str) -> str:
        parsed = urlparse(self._endpoint)
        encoded = quote(key, safe="/-_.~")
        base_path = parsed.path.rstrip("/")
        if self._path_style:
            return f"{self._endpoint}/{self._bucket}/{encoded}"
        host = parsed.hostname or ""
        netloc = f"{self._bucket}.{host}"
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return f"{parsed.scheme}://{netloc}{base_path}/{encoded}"

    def _authorization(
        self,
        *,
        method: str,
        url: str,
        payload_hash: str,
        content_type: str | None,
    ) -> dict[str, str]:
        parsed = urlparse(url)
        now = self._clock().astimezone(UTC)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        headers = {
            "host": parsed.netloc,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type is not None:
            headers["content-type"] = content_type
        authorization = _sign(
            secret_key=self._secret_key,
            access_key=self._access_key,
            region=self._region,
            method=method,
            canonical_uri=parsed.path or "/",
            headers=headers,
            payload_hash=payload_hash,
            amz_date=amz_date,
        )
        result = {
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "authorization": authorization,
        }
        if content_type is not None:
            result["content-type"] = content_type
        return result

    async def _send(
        self,
        method: str,
        *,
        key: str,
        data: bytes | None = None,
        content_type: str | None = None,
    ) -> httpx2.Response:
        url = self._url(key)
        payload_hash = hashlib.sha256(data).hexdigest() if data is not None else _EMPTY_SHA256
        headers = self._authorization(
            method=method,
            url=url,
            payload_hash=payload_hash,
            content_type=content_type,
        )
        try:
            return await self._client.request(method, url, headers=headers, content=data)
        except (httpx2.TimeoutException, httpx2.TransportError) as exc:
            msg = "the object storage backend is unavailable"
            raise ObjectStorageUnavailableError(msg) from exc

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        _validate_key(key)
        if not data:
            msg = "refusing to store an empty artifact"
            raise EmptyArtifactError(msg)
        response = await self._send(
            "PUT",
            key=key,
            data=data,
            content_type=content_type or "application/octet-stream",
        )
        if response.status_code not in {200, 201, 204}:
            msg = f"the object storage backend rejected the write ({response.status_code})"
            raise ObjectStorageUnavailableError(msg)

    async def get(self, key: str) -> bytes | None:
        _validate_key(key)
        response = await self._send("GET", key=key)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            msg = f"the object storage backend rejected the read ({response.status_code})"
            raise ObjectStorageUnavailableError(msg)
        return response.content

    async def delete(self, key: str) -> None:
        _validate_key(key)
        response = await self._send("DELETE", key=key)
        if response.status_code not in {200, 204, 404}:
            msg = f"the object storage backend rejected the delete ({response.status_code})"
            raise ObjectStorageUnavailableError(msg)

    async def exists(self, key: str) -> bool:
        _validate_key(key)
        response = await self._send("HEAD", key=key)
        if response.status_code == 404:
            return False
        if response.status_code != 200:
            msg = f"the object storage backend rejected the lookup ({response.status_code})"
            raise ObjectStorageUnavailableError(msg)
        return True


def sign_request_for_test(
    *,
    secret_key: str,
    access_key: str,
    region: str,
    method: str,
    canonical_uri: str,
    headers: dict[str, str],
    payload_hash: str,
    amz_date: str,
) -> str:
    """Expose the signer so a test can pin a known vector."""

    return _sign(
        secret_key=secret_key,
        access_key=access_key,
        region=region,
        method=method,
        canonical_uri=canonical_uri,
        headers=headers,
        payload_hash=payload_hash,
        amz_date=amz_date,
    )
