"""MinIO/S3-compatible object storage for original knowledge documents.

Uses the restricted ``cm-documents`` bucket credentials and SigV4 path-style
requests over httpx. Only immutable versioned keys under the tenant prefix are
accepted; errors never include credentials or object contents.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

_OBJECT_KEY_RE = re.compile(
    r"^knowledge/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/"
    r"[a-z0-9][a-z0-9_-]{1,39}/v[0-9]{1,9}/[0-9a-f]{64}\.(?:txt|md)$"
)
_ALGORITHM = "AWS4-HMAC-SHA256"
_REGION = "us-east-1"
_SERVICE = "s3"


class DocumentStorageError(RuntimeError):
    code = "DOCUMENT_STORAGE_ERROR"

    def __init__(self, message: str | None = None, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(message or self.code)


class DocumentNotFoundError(DocumentStorageError):
    code = "DOCUMENT_OBJECT_NOT_FOUND"


@dataclass(frozen=True)
class StoredDocument:
    object_key: str
    sha256: str
    size: int
    content_type: str


def validate_object_key(key: Any) -> str:
    if not isinstance(key, str) or not _OBJECT_KEY_RE.fullmatch(key):
        raise DocumentStorageError("object key is invalid", code="DOCUMENT_KEY_INVALID")
    return key


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


class S3DocumentStore:
    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str = "cm-documents",
        timeout_sec: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not endpoint.startswith(("http://", "https://")):
            raise ValueError("document storage endpoint must be http(s)")
        if not bucket.startswith("cm-") or not bucket.replace("-", "").isalnum():
            raise ValueError("document storage bucket must be cm-*")
        if not access_key or not secret_key:
            raise ValueError("document storage credentials are required")
        if timeout_sec <= 0:
            raise ValueError("document storage timeout must be positive")
        self._endpoint = endpoint.rstrip("/")
        self._parsed = urlsplit(self._endpoint)
        if not self._parsed.netloc:
            raise ValueError("document storage endpoint is invalid")
        self._host = self._parsed.netloc
        self._base_path = self._parsed.path.rstrip("/")
        self._access_key = access_key
        self._secret_key = secret_key
        self._bucket = bucket
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_sec),
            trust_env=False,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "S3DocumentStore":
        return cls(
            endpoint=settings.docs_s3_endpoint,
            access_key=settings.docs_s3_access_key,
            secret_key=settings.docs_s3_secret_key.get_secret_value(),
            bucket=settings.docs_s3_bucket,
            timeout_sec=settings.docs_s3_timeout_sec,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _request_target(self, key: str) -> tuple[str, str]:
        safe_key = validate_object_key(key)
        encoded_key = quote(safe_key, safe="/-_.~")
        path = f"{self._base_path}/{self._bucket}/{encoded_key}"
        return path, f"{self._endpoint}/{self._bucket}/{encoded_key}"

    def _authorization(
        self, method: str, path: str, payload_hash: str, now: datetime
    ) -> dict[str, str]:
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        datestamp = now.strftime("%Y%m%d")
        canonical_headers = (
            f"host:{self._host}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = (
            f"{method}\n{path}\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
        )
        scope = f"{datestamp}/{_REGION}/{_SERVICE}/aws4_request"
        string_to_sign = (
            f"{_ALGORITHM}\n{amz_date}\n{scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )
        signing_key = _hmac(
            ("AWS4" + self._secret_key).encode("utf-8"), datestamp
        )
        signing_key = _hmac(signing_key, _REGION)
        signing_key = _hmac(signing_key, _SERVICE)
        signing_key = _hmac(signing_key, "aws4_request")
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        return {
            "Host": self._host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": (
                f"{_ALGORITHM} Credential={self._access_key}/{scope}, "
                f"SignedHeaders={signed_headers}, Signature={signature}"
            ),
        }

    async def put(
        self, key: str, data: bytes, *, content_type: str = "text/plain"
    ) -> StoredDocument:
        if not isinstance(data, (bytes, bytearray)) or not data:
            raise DocumentStorageError("document bytes are empty", code="DOCUMENT_EMPTY")
        payload = bytes(data)
        payload_hash = hashlib.sha256(payload).hexdigest()
        path, url = self._request_target(key)
        headers = self._authorization(
            "PUT", path, payload_hash, datetime.now(timezone.utc)
        )
        headers["Content-Type"] = content_type
        try:
            response = await self._client.put(url, content=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise DocumentStorageError(
                type(exc).__name__, code="DOCUMENT_STORAGE_UNAVAILABLE"
            ) from None
        if response.status_code not in (200, 201):
            raise DocumentStorageError(
                f"object storage status {response.status_code}",
                code="DOCUMENT_STORAGE_WRITE_FAILED",
            )
        return StoredDocument(
            object_key=validate_object_key(key),
            sha256=payload_hash,
            size=len(payload),
            content_type=content_type,
        )

    async def get(self, key: str) -> bytes:
        path, url = self._request_target(key)
        empty_hash = hashlib.sha256(b"").hexdigest()
        headers = self._authorization(
            "GET", path, empty_hash, datetime.now(timezone.utc)
        )
        try:
            response = await self._client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise DocumentStorageError(
                type(exc).__name__, code="DOCUMENT_STORAGE_UNAVAILABLE"
            ) from None
        if response.status_code == 404:
            raise DocumentNotFoundError("document object was not found")
        if response.status_code != 200:
            raise DocumentStorageError(
                f"object storage status {response.status_code}",
                code="DOCUMENT_STORAGE_READ_FAILED",
            )
        return response.content
