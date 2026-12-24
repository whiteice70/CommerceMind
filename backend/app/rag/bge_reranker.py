"""Local BGE reranker backend used by the isolated optional rerank process.

The model is loaded lazily on the isolated GPU process. Scores are computed
one (query, document) pair at a time to bound activation memory, with FP16 on
CUDA. CUDA OOM is typed and unloads the model to free GPU memory; a later small
probe can reload it after recovery.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

MAX_RERANK_DOCUMENTS = 10
MAX_RERANK_LENGTH = 512


class RerankerBackendError(RuntimeError):
    code = "RERANK_UNAVAILABLE"


class RerankerOOMError(RerankerBackendError):
    code = "RERANK_OOM"


@dataclass(frozen=True)
class RerankBackendResult:
    scores: tuple[float, ...]
    model: str
    device: str
    fp16: bool
    elapsed_ms: float
    metrics: dict[str, Any]


class BgeReranker:
    def __init__(
        self,
        model_path: str | Path,
        *,
        model_name: str = "BAAI/bge-reranker-large",
        device: str = "auto",
        fp16: bool = True,
        max_length: int = MAX_RERANK_LENGTH,
    ) -> None:
        self.model_path = Path(model_path).resolve()
        self.model_name = model_name
        self.requested_device = device
        self.use_fp16 = fp16
        self.max_length = max_length
        self._lock = threading.RLock()
        self._torch: Any = None
        self._tokenizer: Any = None
        self._model: Any = None
        self._device: Any = None
        self._device_name = "unknown"
        self._loaded = False
        self._fp16_enabled = False
        self._load_ms = 0.0

    @property
    def loaded(self) -> bool:
        return self._loaded

    def load(self) -> dict[str, Any]:
        if self._loaded:
            return self.metrics()
        if not self.model_path.is_dir():
            raise RerankerBackendError("reranker model directory is missing")
        with self._lock:
            if self._loaded:
                return self.metrics()
            started = time.perf_counter()
            try:
                import torch
                from transformers import AutoModelForSequenceClassification, AutoTokenizer
            except ImportError as exc:
                raise RerankerBackendError(
                    f"reranker runtime missing: {type(exc).__name__}"
                ) from None
            if self.requested_device == "auto":
                target = "cuda" if torch.cuda.is_available() else "cpu"
            else:
                target = self.requested_device
                if target == "cuda" and not torch.cuda.is_available():
                    raise RerankerBackendError("CUDA was requested but is unavailable")
            try:
                dtype = torch.float16 if target == "cuda" and self.use_fp16 else torch.float32
                tokenizer = AutoTokenizer.from_pretrained(
                    str(self.model_path), local_files_only=True
                )
                model = AutoModelForSequenceClassification.from_pretrained(
                    str(self.model_path), local_files_only=True, torch_dtype=dtype
                )
                model.to(target)
                model.eval()
            except RuntimeError as exc:
                if "out of memory" in str(exc).lower():
                    raise RerankerOOMError("reranker load ran out of GPU memory") from None
                raise RerankerBackendError(
                    f"reranker load failed: {type(exc).__name__}"
                ) from None
            self._torch = torch
            self._tokenizer = tokenizer
            self._model = model
            self._device = torch.device(target)
            self._device_name = (
                torch.cuda.get_device_name(self._device) if target == "cuda" else "cpu"
            )
            self._fp16_enabled = bool(target == "cuda" and self.use_fp16)
            self._loaded = True
            self._load_ms = round((time.perf_counter() - started) * 1000, 3)
            self.metrics()
        return self.metrics()

    def unload(self) -> dict[str, Any]:
        with self._lock:
            self._model = None
            self._tokenizer = None
            self._loaded = False
            torch = self._torch
            device = self._device
            self._device = None
            if torch is not None:
                try:
                    if device is not None and device.type == "cuda":
                        torch.cuda.empty_cache()
                except Exception:  # noqa: BLE001
                    pass
        return {"unloaded": True}

    def metrics(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "model": self.model_name,
            "model_path": str(self.model_path),
            "loaded": self._loaded,
            "device": str(self._device) if self._device is not None else "unloaded",
            "device_name": self._device_name,
            "cuda": bool(self._device is not None and self._device.type == "cuda"),
            "fp16": self._fp16_enabled,
            "torch_version": getattr(self._torch, "__version__", None),
            "load_ms": self._load_ms,
            "max_memory_allocated_mb": 0.0,
            "max_memory_reserved_mb": 0.0,
            "memory_allocated_mb": 0.0,
            "memory_total_mb": 0.0,
            "max_documents": MAX_RERANK_DOCUMENTS,
            "max_length": self.max_length,
        }
        if self._torch is not None and self._device is not None and self._device.type == "cuda":
            torch = self._torch
            index = self._device.index if self._device.index is not None else 0
            mib = 1024 * 1024
            info.update(
                {
                    "max_memory_allocated_mb": round(
                        torch.cuda.max_memory_allocated(index) / mib, 2
                    ),
                    "max_memory_reserved_mb": round(
                        torch.cuda.max_memory_reserved(index) / mib, 2
                    ),
                    "memory_allocated_mb": round(
                        torch.cuda.memory_allocated(index) / mib, 2
                    ),
                    "memory_total_mb": round(
                        torch.cuda.get_device_properties(index).total_memory / mib, 2
                    ),
                }
            )
        return info

    def _oom(self) -> "RerankerOOMError":
        torch = self._torch
        if torch is not None:
            try:
                torch.cuda.empty_cache()
            except Exception:  # noqa: BLE001
                pass
        self.unload()
        return RerankerOOMError("reranker inference ran out of GPU memory")

    def score(
        self,
        query: str,
        documents: Sequence[str],
        *,
        max_length: int | None = None,
    ) -> RerankBackendResult:
        if not isinstance(query, str) or not query.strip() or len(query) > 1000:
            raise RerankerBackendError("rerank query is invalid")
        if isinstance(documents, (str, bytes)) or not isinstance(documents, Sequence):
            raise RerankerBackendError("rerank documents must be a sequence")
        if not 1 <= len(documents) <= MAX_RERANK_DOCUMENTS:
            raise RerankerBackendError("rerank documents must contain 1..10 texts")
        cleaned: list[str] = []
        for document in documents:
            if not isinstance(document, str) or not document.strip() or len(document) > 4000:
                raise RerankerBackendError("rerank document is invalid")
            cleaned.append(document)
        length = self.max_length if max_length is None else max_length
        if (
            isinstance(length, bool)
            or not isinstance(length, int)
            or not 1 <= length <= MAX_RERANK_LENGTH
        ):
            raise RerankerBackendError("rerank max_length must be in [1, 512]")
        if not self._loaded:
            self.load()
        torch = self._torch
        device = self._device
        started = time.perf_counter()
        scores: list[float] = []
        with self._lock:
            try:
                with torch.inference_mode():
                    for document in cleaned:
                        encoded = self._tokenizer(
                            query,
                            document,
                            padding=True,
                            truncation=True,
                            max_length=length,
                            return_tensors="pt",
                        )
                        encoded = {key: value.to(device) for key, value in encoded.items()}
                        logits = self._model(**encoded).logits.reshape(-1)
                        scores.append(float(logits[0].detach().float().item()))
                    if device.type == "cuda":
                        torch.cuda.synchronize(device)
            except torch.cuda.OutOfMemoryError:
                raise self._oom() from None
            except RuntimeError as exc:
                if "out of memory" in str(exc).lower():
                    raise self._oom() from None
                raise RerankerBackendError(
                    f"rerank failed: {type(exc).__name__}"
                ) from None
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        return RerankBackendResult(
            scores=tuple(scores),
            model=self.model_name,
            device=str(device),
            fp16=self._fp16_enabled,
            elapsed_ms=elapsed_ms,
            metrics=self.metrics(),
        )
