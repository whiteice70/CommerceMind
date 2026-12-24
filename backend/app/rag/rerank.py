"""Optional BGE reranker client, guard and bounded fallback.

Reranking is disabled by default. When enabled, only already-verified top
candidates (at most 10) are sent to the adapter. Any timeout, transport error
or CUDA OOM returns the original RRF order unchanged and records a typed
fallback status; after OOM the reranker is marked unloaded and must pass a
small probe before it is used again. The guard never reports model quality for
a fallback run.
"""
from __future__ import annotations

import asyncio
import inspect
import math
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import httpx

RERANK_MODEL_DEFAULT = "BAAI/bge-reranker-large"
MAX_RERANK_DOCUMENTS = 10
MAX_RERANK_DOC_CHARS = 4000
MAX_RERANK_QUERY_CHARS = 1000


class RerankError(RuntimeError):
    code = "RERANK_UNAVAILABLE"

    def __init__(self, message: str | None = None, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        super().__init__(message or self.code)


class RerankTimeoutError(RerankError):
    code = "RERANK_TIMEOUT"


class RerankUnavailableError(RerankError):
    code = "RERANK_UNAVAILABLE"


class RerankOOMError(RerankError):
    code = "RERANK_OOM"


@dataclass(frozen=True)
class RerankResult:
    scores: tuple[float, ...]
    model: str = ""
    device: str = ""
    fp16: bool = False
    elapsed_ms: float = 0.0
    metrics: dict[str, Any] | None = None


@dataclass(frozen=True)
class RerankOutcome:
    order: tuple[int, ...]
    status: str
    applied: bool
    degraded: bool
    reason: str | None = None
    scores: tuple[float, ...] | None = None
    model: str | None = None


class HttpReranker:
    """HTTP client for the isolated optional reranker process."""

    def __init__(
        self,
        base_url: str,
        *,
        model: str = RERANK_MODEL_DEFAULT,
        timeout_sec: float = 1.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError("rerank service URL must be http(s)")
        if timeout_sec <= 0:
            raise ValueError("rerank timeout must be positive")
        self.model = model
        self.timeout_sec = timeout_sec
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_sec),
            trust_env=False,
            transport=transport,
        )

    @classmethod
    def from_settings(cls, settings: Any) -> "HttpReranker":
        return cls(
            settings.rerank_service_url,
            model=settings.rerank_model,
            timeout_sec=settings.rerank_timeout_sec,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self, *, timeout: float | None = None) -> dict[str, Any]:
        try:
            response = await self._client.get(
                "/health",
                timeout=timeout if timeout is not None else self._client.timeout,
            )
        except httpx.TimeoutException:
            raise RerankTimeoutError("rerank health timed out") from None
        except httpx.HTTPError as exc:
            raise RerankUnavailableError(type(exc).__name__) from None
        if response.status_code != 200:
            raise RerankUnavailableError(f"rerank health status {response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise RerankUnavailableError("rerank health response invalid") from None
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise RerankUnavailableError("rerank service not ready")
        return payload

    @staticmethod
    def _validate(query: Any, documents: Any) -> tuple[str, tuple[str, ...]]:
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_RERANK_QUERY_CHARS or "\x00" in query:
            raise RerankUnavailableError("rerank query is invalid")
        if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
            raise RerankUnavailableError("rerank documents must be a sequence")
        if not 1 <= len(documents) <= MAX_RERANK_DOCUMENTS:
            raise RerankUnavailableError("rerank documents must contain 1..10 texts")
        cleaned: list[str] = []
        for document in documents:
            if not isinstance(document, str) or not document.strip():
                raise RerankUnavailableError("rerank document is invalid")
            if len(document) > MAX_RERANK_DOC_CHARS or "\x00" in document:
                raise RerankUnavailableError("rerank document is too long")
            cleaned.append(document)
        return query.strip(), tuple(cleaned)

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> RerankResult:
        checked_query, checked_docs = self._validate(query, documents)
        try:
            response = await self._client.post(
                "/rerank",
                json={"query": checked_query, "documents": list(checked_docs)},
                timeout=(
                    timeout
                    if timeout is not None
                    else self._client.timeout
                ),
            )
        except httpx.TimeoutException:
            raise RerankTimeoutError("rerank request timed out") from None
        except httpx.HTTPError as exc:
            raise RerankUnavailableError(type(exc).__name__) from None
        if response.status_code == 503:
            try:
                code = response.json().get("error")
            except ValueError:
                code = None
            if code == "rerank_oom":
                raise RerankOOMError("rerank service is out of GPU memory")
            raise RerankUnavailableError("rerank service unavailable")
        if response.status_code != 200:
            raise RerankUnavailableError(f"rerank status {response.status_code}")
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("payload")
            raw_scores = payload["scores"]
            if not isinstance(raw_scores, list) or len(raw_scores) != len(checked_docs):
                raise ValueError("scores shape")
            scores: list[float] = []
            for raw in raw_scores:
                if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                    raise ValueError("score type")
                score = float(raw)
                if not math.isfinite(score):
                    raise ValueError("score finite")
                scores.append(score)
            return RerankResult(
                scores=tuple(scores),
                model=str(payload.get("model", self.model)),
                device=str(payload.get("device", "unknown")),
                fp16=bool(payload.get("fp16", False)),
                elapsed_ms=float(payload.get("elapsed_ms", 0.0)),
                metrics=payload.get("metrics") if isinstance(payload.get("metrics"), dict) else {},
            )
        except (KeyError, TypeError, ValueError):
            raise RerankUnavailableError("rerank response invalid") from None

    async def unload(self, *, timeout: float | None = None) -> bool:
        try:
            response = await self._client.post(
                "/rerank/unload",
                timeout=timeout if timeout is not None else self._client.timeout,
            )
            return response.status_code == 200
        except httpx.HTTPError:
            return False


class RerankGuard:
    """Bounded rerank wrapper with deterministic fallback and OOM probing."""

    def __init__(
        self,
        adapter: Any,
        *,
        timeout_sec: float = 1.0,
        probe_timeout_sec: float = 1.0,
        top_n: int = MAX_RERANK_DOCUMENTS,
        enabled: bool = True,
        resource_guard: Any | None = None,
        on_oom: Callable[[str], Any] | None = None,
        unload_on_oom: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if timeout_sec <= 0 or probe_timeout_sec <= 0:
            raise ValueError("rerank timeouts must be positive")
        if isinstance(top_n, bool) or not isinstance(top_n, int) or not 1 <= top_n <= MAX_RERANK_DOCUMENTS:
            raise ValueError("rerank top_n must be in [1, 10]")
        self._adapter = adapter
        self._timeout = float(timeout_sec)
        self._probe_timeout = float(probe_timeout_sec)
        self._top_n = top_n
        self._enabled = bool(enabled)
        self._resource_guard = resource_guard
        self._on_oom = on_oom
        self._unload_on_oom = bool(unload_on_oom)
        self._clock = clock
        self._unloaded = False
        self._reason: str | None = None
        self._stats: dict[str, int] = {
            "attempts": 0,
            "applied": 0,
            "timeout_fallbacks": 0,
            "error_fallbacks": 0,
            "oom_fallbacks": 0,
            "unloaded_fallbacks": 0,
            "unloads": 0,
            "probes": 0,
            "probe_successes": 0,
            "probe_failures": 0,
        }

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def top_n(self) -> int:
        return self._top_n

    @property
    def unloaded(self) -> bool:
        return self._unloaded

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    @staticmethod
    def _fallback(
        count: int, status: str, reason: str | None
    ) -> RerankOutcome:
        return RerankOutcome(
            order=tuple(range(count)),
            status=status,
            applied=False,
            degraded=True,
            reason=reason,
            scores=None,
            model=None,
        )

    async def rerank(self, query: str, documents: Sequence[str]) -> RerankOutcome:
        docs = tuple(documents)
        if not 1 <= len(docs) <= self._top_n:
            raise ValueError(f"rerank requires 1..{self._top_n} documents")
        if not self._enabled:
            return RerankOutcome(
                order=tuple(range(len(docs))),
                status="disabled",
                applied=False,
                degraded=False,
                reason="rerank_disabled",
                scores=None,
                model=None,
            )
        if self._unloaded:
            self._stats["unloaded_fallbacks"] += 1
            return self._fallback(
                len(docs), "unloaded_fallback", self._reason or "rerank_unloaded"
            )
        self._stats["attempts"] += 1
        try:
            result = await asyncio.wait_for(
                self._adapter.rerank(query, list(docs)),
                timeout=self._timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            self._stats["timeout_fallbacks"] += 1
            return self._fallback(len(docs), "timeout_fallback", "rerank_timeout")
        except RerankOOMError:
            self._stats["oom_fallbacks"] += 1
            await self._handle_oom()
            return self._fallback(len(docs), "oom_fallback", "rerank_oom")
        except RerankError as exc:
            self._stats["error_fallbacks"] += 1
            return self._fallback(
                len(docs), "error_fallback", str(getattr(exc, "code", "RERANK_ERROR")).lower()
            )
        except Exception as exc:  # noqa: BLE001 - fallback never leaks details
            self._stats["error_fallbacks"] += 1
            return self._fallback(
                len(docs), "error_fallback", f"rerank_{type(exc).__name__.lower()}"
            )
        scores = getattr(result, "scores", None)
        if (
            not isinstance(scores, (list, tuple))
            or len(scores) != len(docs)
            or any(
                isinstance(score, bool)
                or not isinstance(score, (int, float))
                or not math.isfinite(float(score))
                for score in scores
            )
        ):
            self._stats["error_fallbacks"] += 1
            return self._fallback(len(docs), "error_fallback", "rerank_invalid_scores")
        normalized = tuple(float(score) for score in scores)
        order = tuple(
            sorted(range(len(docs)), key=lambda index: (-normalized[index], index))
        )
        self._stats["applied"] += 1
        return RerankOutcome(
            order=order,
            status="applied",
            applied=True,
            degraded=False,
            reason=None,
            scores=normalized,
            model=getattr(result, "model", None),
        )

    async def _handle_oom(self) -> None:
        self._unloaded = True
        self._reason = "rerank_oom"
        self._stats["unloads"] += 1
        if self._resource_guard is not None:
            note = getattr(self._resource_guard, "note_oom", None)
            if callable(note):
                note("rerank_oom")
        if self._unload_on_oom:
            unload = getattr(self._adapter, "unload", None)
            if callable(unload):
                try:
                    result = unload()
                    if inspect.isawaitable(result):
                        await result
                except Exception:  # noqa: BLE001 - unload is best effort
                    pass
        if self._on_oom is not None:
            try:
                result = self._on_oom("rerank_oom")
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001 - cleanup callback failure is contained
                pass

    async def probe_and_resume(self) -> bool:
        """Probe with a tiny request; only a valid response re-enables rerank."""
        if not self._enabled:
            return False
        self._stats["probes"] += 1
        try:
            result = await asyncio.wait_for(
                self._adapter.rerank("恢复探测", ["恢复探测文档"]),
                timeout=self._probe_timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            self._stats["probe_failures"] += 1
            self._unloaded = True
            self._reason = "rerank_timeout"
            return False
        except RerankOOMError:
            self._stats["probe_failures"] += 1
            self._unloaded = True
            self._reason = "rerank_oom"
            return False
        except RerankError as exc:
            self._stats["probe_failures"] += 1
            self._unloaded = True
            self._reason = str(getattr(exc, "code", "RERANK_ERROR")).lower()
            return False
        scores = getattr(result, "scores", None)
        if (
            not isinstance(scores, (list, tuple))
            or len(scores) != 1
            or isinstance(scores[0], bool)
            or not isinstance(scores[0], (int, float))
            or not math.isfinite(float(scores[0]))
        ):
            self._stats["probe_failures"] += 1
            self._unloaded = True
            self._reason = "rerank_invalid_scores"
            return False
        self._unloaded = False
        self._reason = None
        self._stats["probe_successes"] += 1
        return True

    async def aclose(self) -> None:
        close = getattr(self._adapter, "aclose", None)
        if callable(close):
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception:  # noqa: BLE001
                pass
