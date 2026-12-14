"""S3 object-store adapter: signing, bounded operations and fail-closed settings."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import httpx2
import pytest
from pydantic import SecretStr, ValidationError

from test_resolution.adapters.storage.s3 import S3ArtifactStore
from test_resolution.config.settings import AppEnvironment, Settings
from test_resolution.domain.errors import (
    EmptyArtifactError,
    InvalidArtifactReferenceError,
    ObjectStorageUnavailableError,
)

CLOCK = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "app_env": AppEnvironment.TEST,
        "object_storage_backend": "s3",
        "s3_endpoint_url": "https://s3.example.test",
        "s3_bucket": "evidence-bucket",
        "s3_region": "eu-west-1",
        "s3_access_key_id": SecretStr("AKIAEXAMPLEACCESS"),
        "s3_secret_access_key": SecretStr("secret-key-value"),
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _client(handler: object) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.MockTransport(handler))  # type: ignore[arg-type]


async def test_put_signs_the_request_and_uploads_the_exact_bytes() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200)

    store = S3ArtifactStore(settings=make_settings(), client=_client(handler), clock=lambda: CLOCK)
    payload = b"redacted evidence"

    await store.put("evidence/abc/report.txt", payload, content_type="text/plain")

    request = seen[0]
    assert request.method == "PUT"
    assert request.url.path == "/evidence-bucket/evidence/abc/report.txt"
    assert request.content == payload
    authorization = request.headers["authorization"]
    assert authorization.startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAEXAMPLEACCESS/20261212/eu-west-1/s3/aws4_request"
    )
    assert "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date" in authorization
    assert request.headers["x-amz-content-sha256"] == hashlib.sha256(payload).hexdigest()
    assert "secret-key-value" not in authorization
    assert request.headers["content-type"] == "text/plain"


async def test_get_returns_content_and_maps_missing_to_none() -> None:
    responses = [httpx2.Response(200, content=b"payload"), httpx2.Response(404)]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return responses.pop(0)

    store = S3ArtifactStore(settings=make_settings(), client=_client(handler), clock=lambda: CLOCK)

    assert await store.get("evidence/a") == b"payload"
    assert await store.get("evidence/missing") is None


async def test_exists_uses_head() -> None:
    seen: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.method)
        return httpx2.Response(200)

    store = S3ArtifactStore(settings=make_settings(), client=_client(handler), clock=lambda: CLOCK)

    assert await store.exists("evidence/a") is True
    assert seen == ["HEAD"]


async def test_delete_tolerates_an_absent_object() -> None:
    store = S3ArtifactStore(
        settings=make_settings(),
        client=_client(lambda request: httpx2.Response(404)),
        clock=lambda: CLOCK,
    )

    await store.delete("evidence/a")


async def test_storage_errors_expose_only_the_status() -> None:
    store = S3ArtifactStore(
        settings=make_settings(),
        client=_client(lambda request: httpx2.Response(500)),
        clock=lambda: CLOCK,
    )

    with pytest.raises(ObjectStorageUnavailableError) as raised:
        await store.get("evidence/a")

    assert "500" in str(raised.value)
    assert "secret-key-value" not in str(raised.value)


async def test_transport_failures_are_wrapped() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("no route")

    store = S3ArtifactStore(settings=make_settings(), client=_client(handler), clock=lambda: CLOCK)

    with pytest.raises(ObjectStorageUnavailableError, match="unavailable"):
        await store.put("evidence/a", b"data", content_type="text/plain")


@pytest.mark.parametrize(
    "key",
    ["/absolute", "../escape", "a/../../b", "a\\b", "dir/", ""],
)
async def test_unsafe_keys_are_rejected(key: str) -> None:
    store = S3ArtifactStore(
        settings=make_settings(),
        client=_client(lambda request: httpx2.Response(200)),
        clock=lambda: CLOCK,
    )

    with pytest.raises(InvalidArtifactReferenceError):
        await store.get(key)


async def test_empty_objects_are_rejected() -> None:
    store = S3ArtifactStore(
        settings=make_settings(),
        client=_client(lambda request: httpx2.Response(200)),
        clock=lambda: CLOCK,
    )

    with pytest.raises(EmptyArtifactError):
        await store.put("evidence/a", b"", content_type="text/plain")


async def test_virtual_host_style_places_the_bucket_in_the_host() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200)

    store = S3ArtifactStore(
        settings=make_settings(s3_force_path_style=False),
        client=_client(handler),
        clock=lambda: CLOCK,
    )

    await store.put("evidence/a", b"data", content_type="text/plain")

    assert seen[0].url.host == "evidence-bucket.s3.example.test"
    assert seen[0].url.path == "/evidence/a"


async def test_signature_is_deterministic_for_a_fixed_clock() -> None:
    signatures: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        signatures.append(request.headers["authorization"])
        return httpx2.Response(200)

    store = S3ArtifactStore(settings=make_settings(), client=_client(handler), clock=lambda: CLOCK)

    await store.put("evidence/a", b"data", content_type="text/plain")
    await store.put("evidence/a", b"data", content_type="text/plain")

    assert signatures[0] == signatures[1]


def test_s3_requires_credentials_bucket_and_endpoint() -> None:
    with pytest.raises(ValidationError, match="S3_BUCKET"):
        make_settings(s3_bucket="")
    with pytest.raises(ValidationError, match="S3_ACCESS_KEY_ID"):
        make_settings(s3_access_key_id=SecretStr(""), s3_secret_access_key=SecretStr(""))
    with pytest.raises(ValidationError, match="S3_ENDPOINT_URL"):
        make_settings(s3_endpoint_url="")
    with pytest.raises(ValidationError):
        make_settings(s3_bucket="UPPERCASE")


def test_s3_requires_https_outside_local_test() -> None:
    with pytest.raises(ValidationError, match="https"):
        make_settings(
            app_env=AppEnvironment.STAGING,
            s3_endpoint_url="http://s3.example.test",
            ci_webhook_secret=SecretStr("webhook"),
            api_auth_token=SecretStr("api"),
            api_evidence_read_token=SecretStr("evidence"),
            git_allowed_repositories="bank/repo",
            git_allowed_branches="main",
        )
