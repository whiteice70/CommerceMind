"""Local BGE-M3 dense embedding backend used by the separate GPU process.

Dimensions are fixed at 1024. Inference runs in FP16 on CUDA when available,
in bounded batches, with a single lock so one process owns the GPU model and
online queries take precedence. OOM is surfaced as a typed error so callers
can pause batch inference and probe with a small request later.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

EMBED_DIM = 1024
MAX_INPUT_TOKENS = 512
MAX_BATCH = 8


class EmbeddingBackendError(RuntimeError):
    code = "EMBEDDING_UNAVAILABLE"


class EmbeddingOOMError(EmbeddingBackendError):
    code = "EMBEDDING_OOM"


@dataclass(frozen=True)
class EmbeddingVectors:
    vectors: tuple[tuple[float, ...], ...]
    model: str
    dim: int
    device: str
    fp16: bool
    elapsed_ms: float
    metrics: dict[str, Any]


class BgeM3Embedder:
    def __init__(
        self,
        model_path: str | Path,
        *,
        model_name: str = "BAAI/bge-m3",
        device: str = "auto",
        fp16: bool = True,
    ) -> None:
        self.model_path = Path(model_path).resolve()
        self.model_name = model_name
        self.requested_device = device
        self.use_fp16 = fp16
        self._lock = threading.Lock()
        self._torch: Any = None
        self._tokenizer: Any = None
        self._model: Any = None
        self._device: Any = None
        self._device_name = "unknown"
        self._loaded = False
        self._load_ms = 0.0
        self._fp16_enabled = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    def load(self) -> dict[str, Any]:
        if self._loaded:
            return self.metrics()
        if not self.model_path.is_dir():
            raise EmbeddingBackendError("BGE-M3 model directory is missing")
        with self._lock:
            if self._loaded:
                return self.metrics()
            started = time.perf_counter()
            try:
                import torch
                from transformers import AutoModel, AutoTokenizer
            except ImportError as exc:
                raise EmbeddingBackendError(f"embedding runtime missing: {type(exc).__name__}") from None
            if self.requested_device == "auto":
                target = "cuda" if torch.cuda.is_available() else "cpu"
            else:
                target = self.requested_device
                if target == "cuda" and not torch.cuda.is_available():
                    raise EmbeddingBackendError("CUDA was requested but is unavailable")
            try:
                dtype = torch.float16 if target == "cuda" and self.use_fp16 else torch.float32
                tokenizer = AutoTokenizer.from_pretrained(
                    str(self.model_path), local_files_only=True
                )
                model = AutoModel.from_pretrained(
                    str(self.model_path), local_files_only=True, torch_dtype=dtype
                )
                model.to(target)
                model.eval()
            except RuntimeError as exc:
                if "out of memory" in str(exc).lower():
                    raise EmbeddingOOMError("model load ran out of GPU memory") from None
                raise EmbeddingBackendError(f"model load failed: {type(exc).__name__}") from None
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

    def metrics(self) -> dict[str, Any]:
        info: dict[str, Any] = {
            "model": self.model_name,
            "model_path": str(self.model_path),
            "dim": EMBED_DIM,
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
            "max_batch_size": 8,
            "max_input_tokens": MAX_INPUT_TOKENS,
        }
        if self._torch is not None and self._device is not None and self._device.type == "cuda":
            torch = self._torch
            index = self._device.index if self._device.index is not None else 0
            mib = 1024 * 1024
            info.update(
                {
                    "max_memory_allocated_mb": round(torch.cuda.max_memory_allocated(index) / mib, 2),
                    "max_memory_reserved_mb": round(torch.cuda.max_memory_reserved(index) / mib, 2),
                    "memory_allocated_mb": round(torch.cuda.memory_allocated(index) / mib, 2),
                    "memory_total_mb": round(torch.cuda.get_device_properties(index).total_memory / mib, 2),
                }
            )
        return info

    def encode(
        self,
        texts: Sequence[str],
        *,
        batch_size: int = MAX_BATCH,
        max_length: int = MAX_INPUT_TOKENS,
    ) -> EmbeddingVectors:
        if not self._loaded:
            self.load()
        if not isinstance(texts, Sequence) or isinstance(texts, (str, bytes)) or not texts:
            raise EmbeddingBackendError("texts must be a non-empty list")
        if len(texts) > MAX_BATCH:
            raise EmbeddingBackendError(f"online batch exceeds {MAX_BATCH} texts")
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= MAX_BATCH:
            raise EmbeddingBackendError("batch_size must be in [1, 8]")
        if isinstance(max_length, bool) or not isinstance(max_length, int) or not 1 <= max_length <= MAX_INPUT_TOKENS:
            raise EmbeddingBackendError("max_length must be in [1, 512]")
        cleaned: list[str] = []
        for text in texts:
            if not isinstance(text, str) or not text.strip() or len(text) > 40_000:
                raise EmbeddingBackendError("embedding text is invalid")
            cleaned.append(text)
        torch = self._torch
        device = self._device
        started = time.perf_counter()
        vectors: list[tuple[float, ...]] = []
        with self._lock:
            try:
                with torch.inference_mode():
                    for start in range(0, len(cleaned), batch_size):
                        batch = cleaned[start : start + batch_size]
                        encoded = self._tokenizer(
                            batch,
                            padding=True,
                            truncation=True,
                            max_length=min(max_length, MAX_INPUT_TOKENS),
                            return_tensors="pt",
                        )
                        encoded = {k: v.to(device) for k, v in encoded.items()}
                        output = self._model(**encoded)
                        dense = torch.nn.functional.normalize(
                            output.last_hidden_state[:, 0].float(), p=2, dim=1
                        )
                        vectors.extend(tuple(float(x) for x in row) for row in dense.detach().cpu().tolist())
                if device.type == "cuda":
                    torch.cuda.synchronize(device)
            except torch.cuda.OutOfMemoryError:
                torch.cuda.empty_cache()
                raise EmbeddingOOMError("embedding inference ran out of GPU memory") from None
            except RuntimeError as exc:
                if "out of memory" in str(exc).lower():
                    torch.cuda.empty_cache()
                    raise EmbeddingOOMError("embedding inference ran out of GPU memory") from None
                raise EmbeddingBackendError(f"embedding failed: {type(exc).__name__}") from None
        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        if any(len(v) != EMBED_DIM for v in vectors):
            raise EmbeddingBackendError("model returned an unexpected vector dimension")
        return EmbeddingVectors(
            vectors=tuple(vectors),
            model=self.model_name,
            dim=EMBED_DIM,
            device=str(self._device),
            fp16=self._fp16_enabled,
            elapsed_ms=elapsed_ms,
            metrics=self.metrics(),
        )
