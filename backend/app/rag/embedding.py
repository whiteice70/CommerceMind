"""HTTP client for the isolated BGE-M3 service and degradation guard.

The API process never imports torch. On embedding timeout/OOM/unavailability
vector search is skipped (callers can keep keyword recall), batch inference is
paused, and a small probe request restores processing after recovery.
"""
from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

from app.rag.bge_m3 import EMBED_DIM, MAX_BATCH, MAX_INPUT_TOKENS


class EmbeddingError(RuntimeError):
    code = "EMBEDDING_UNAVAILABLE"


class EmbeddingTimeoutError(EmbeddingError):
    code = "EMBEDDING_TIMEOUT"


class EmbeddingUnavailableError(EmbeddingError):
    code = "EMBEDDING_UNAVAILABLE"


@dataclass(frozen=True)
class EmbeddingResult:
    vectors: tuple[tuple[float, ...], ...]
    model: str
    dim: int
    device: str
    elapsed_ms: float
    metrics: dict[str, Any]


def validate_vector(vector: Any, *, dim: int = EMBED_DIM) -> tuple[float, ...]:
    if not isinstance(vector, (list, tuple)) or len(vector) != dim:
        raise EmbeddingUnavailableError("embedding vector dimension mismatch")
    result: list[float] = []
    for value in vector:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise EmbeddingUnavailableError("embedding vector contains non-numeric value")
        number = float(value)
        if not math.isfinite(number):
            raise EmbeddingUnavailableError("embedding vector contains non-finite value")
        result.append(number)
    if not any(abs(v) > 0 for v in result):
        raise EmbeddingUnavailableError("embedding vector is zero")
    return tuple(result)


class RemoteEmbeddingClient:
    def __init__(
        self,
        base_url: str,
        *,
        model: str = "BAAI/bge-m3",
        dim: int = EMBED_DIM,
        timeout_sec: float = 5.0,
        batch_size: int = 8,
        max_length: int = MAX_INPUT_TOKENS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise ValueError("embedding service URL must be http(s)")
        if dim != EMBED_DIM:
            raise ValueError("embedding dimension must be 1024")
        if timeout_sec <= 0:
            raise ValueError("embedding timeout must be positive")
        if not 1 <= batch_size <= MAX_BATCH:
            raise ValueError("embedding batch size must be in [1, 8]")
        if not 1 <= max_length <= MAX_INPUT_TOKENS:
            raise ValueError("embedding max_length must be in [1, 512]")
        self.model = model
        self.dim = dim
        self.batch_size = batch_size
        self.max_length = max_length
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_sec),
            trust_env=False,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "RemoteEmbeddingClient":
        return cls(
            settings.embed_service_url,
            model=settings.embed_model,
            dim=settings.embed_dim,
            timeout_sec=settings.embed_timeout_sec,
            batch_size=settings.embed_batch,
            max_length=settings.embed_max_length,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self, *, timeout: float | None = None) -> dict[str, Any]:
        try:
            response = await self._client.get(
                "/health", timeout=timeout if timeout is not None else self._client.timeout
            )
        except httpx.TimeoutException:
            raise EmbeddingTimeoutError("embedding health timed out") from None
        except httpx.HTTPError as exc:
            raise EmbeddingUnavailableError(type(exc).__name__) from None
        if response.status_code != 200:
            raise EmbeddingUnavailableError(f"embedding health status {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise EmbeddingUnavailableError("embedding health response invalid") from None
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise EmbeddingUnavailableError("embedding service not ready")
        return payload

    async def embed(
        self,
        texts: Sequence[str],
        *,
        batch_size: int | None = None,
        max_length: int | None = None,
        timeout: float | None = None,
    ) -> EmbeddingResult:
        if not isinstance(texts, Sequence) or isinstance(texts, (str, bytes)) or not texts:
            raise EmbeddingUnavailableError("texts must be a non-empty list")
        size = self.batch_size if batch_size is None else batch_size
        length = self.max_length if max_length is None else max_length
        if not 1 <= size <= MAX_BATCH or len(texts) > size:
            raise EmbeddingUnavailableError("text batch exceeds configured limit")
        if not 1 <= length <= MAX_INPUT_TOKENS:
            raise EmbeddingUnavailableError("max_length exceeds 512")
        for text in texts:
            if not isinstance(text, str) or not text.strip():
                raise EmbeddingUnavailableError("embedding text is invalid")
        try:
            response = await self._client.post(
                "/embed",
                json={"texts": list(texts), "batch_size": size, "max_length": length},
                timeout=timeout if timeout is not None else self._client.timeout,
            )
        except httpx.TimeoutException:
            raise EmbeddingTimeoutError("embedding request timed out") from None
        except httpx.HTTPError as exc:
            raise EmbeddingUnavailableError(type(exc).__name__) from None
        if response.status_code == 503:
            try:
                code = response.json().get("error")
            except ValueError:
                code = None
            if code == "embedding_oom":
                raise EmbeddingUnavailableError("embedding_oom")
            raise EmbeddingUnavailableError("embedding service unavailable")
        if response.status_code != 200:
            raise EmbeddingUnavailableError(f"embedding status {response.status_code}")
        try:
            payload = response.json()
            raw_vectors = payload["vectors"]
            result_dim = int(payload.get("dim", self.dim))
            if result_dim != self.dim or len(raw_vectors) != len(texts):
                raise ValueError("shape mismatch")
            vectors = tuple(validate_vector(v, dim=self.dim) for v in raw_vectors)
            return EmbeddingResult(
                vectors=vectors,
                model=str(payload.get("model", self.model)),
                dim=result_dim,
                device=str(payload.get("device", "unknown")),
                elapsed_ms=float(payload.get("elapsed_ms", 0.0)),
                metrics=payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {},
            )
        except (KeyError, TypeError, ValueError, EmbeddingUnavailableError) as exc:
            if isinstance(exc, EmbeddingUnavailableError):
                raise
            raise EmbeddingUnavailableError("embedding response invalid") from None


@dataclass(frozen=True)
class BatchEmbeddingOutcome:
    processed: tuple[tuple[str, tuple[float, ...]], ...]
    pending: tuple[tuple[str, str], ...]
    paused: bool
    reason: str | None


class EmbeddingGuard:
    """Degrade vector paths on interruption and probe before resuming batches."""

    def __init__(
        self,
        client: RemoteEmbeddingClient,
        *,
        batch_size: int = 8,
        probe_timeout_sec: float = 2.0,
    ) -> None:
        if not 1 <= batch_size <= MAX_BATCH:
            raise ValueError("batch_size must be in [1, 8]")
        self._client = client
        self._batch_size = batch_size
        self._probe_timeout = probe_timeout_sec
        self.paused = False
        self.reason: str | None = None

    async def embed_query(self, text: str) -> EmbeddingResult | None:
        if self.paused:
            return None
        try:
            return await self._client.embed([text], batch_size=1)
        except EmbeddingError as exc:
            self.paused = True
            self.reason = exc.code.lower()
            return None

    async def embed_documents(
        self, items: Sequence[tuple[str, str]]
    ) -> BatchEmbeddingOutcome:
        if self.paused:
            return BatchEmbeddingOutcome((), tuple(items), True, self.reason)
        processed: list[tuple[str, tuple[float, ...]]] = []
        remaining = list(items)
        while remaining:
            chunk = remaining[: self._batch_size]
            try:
                result = await self._client.embed(
                    [text for _, text in chunk],
                    batch_size=len(chunk),
                )
            except EmbeddingError as exc:
                self.paused = True
                self.reason = exc.code.lower()
                return BatchEmbeddingOutcome(tuple(processed), tuple(remaining), True, self.reason)
            processed.extend((item_id, vector) for (item_id, _), vector in zip(chunk, result.vectors))
            remaining = remaining[len(chunk):]
        return BatchEmbeddingOutcome(tuple(processed), (), False, None)

    def note_failure(self, reason: str) -> None:
        """Mark vector path unavailable after an outer route timeout."""
        self.paused = True
        self.reason = reason

    async def probe_and_resume(self, sample_text: str = "查询恢复探测") -> bool:
        try:
            await self._client.embed(
                [sample_text], batch_size=1, max_length=64, timeout=self._probe_timeout
            )
        except EmbeddingError as exc:
            self.reason = exc.code.lower()
            self.paused = True
            return False
        self.paused = False
        self.reason = None
        return True
