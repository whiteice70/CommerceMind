"""Isolated BGE-M3 GPU inference service (stdlib HTTP, FP16, 1024-dim)."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_bge_path = ROOT / "backend" / "app" / "rag" / "bge_m3.py"
_spec = importlib.util.spec_from_file_location("cm_bge_m3", _bge_path)
assert _spec is not None and _spec.loader is not None
_bge = importlib.util.module_from_spec(_spec)
sys.modules["cm_bge_m3"] = _bge
_spec.loader.exec_module(_bge)
MAX_BATCH = _bge.MAX_BATCH
MAX_INPUT_TOKENS = _bge.MAX_INPUT_TOKENS
BgeM3Embedder = _bge.BgeM3Embedder
EmbeddingBackendError = _bge.EmbeddingBackendError
EmbeddingOOMError = _bge.EmbeddingOOMError

MAX_BODY_BYTES = 256 * 1024


def _validate_embed_request(payload: object) -> tuple[list[str], int, int]:
    if not isinstance(payload, dict):
        raise ValueError("body must be an object")
    texts = payload.get("texts")
    if not isinstance(texts, list) or not 1 <= len(texts) <= MAX_BATCH:
        raise ValueError("texts must contain 1..8 strings")
    if any(not isinstance(t, str) or not t.strip() for t in texts):
        raise ValueError("texts entries must be non-empty strings")
    batch_size = payload.get("batch_size", MAX_BATCH)
    max_length = payload.get("max_length", MAX_INPUT_TOKENS)
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= MAX_BATCH:
        raise ValueError("batch_size must be in [1, 8]")
    if isinstance(max_length, bool) or not isinstance(max_length, int) or not 1 <= max_length <= MAX_INPUT_TOKENS:
        raise ValueError("max_length must be in [1, 512]")
    return texts, batch_size, max_length


def make_handler(embedder: BgeM3Embedder):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CommerceMindBGE/2.6.1"

        def log_message(self, format, *args):  # noqa: A002 - quiet access logs
            return

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                metrics = embedder.metrics()
                self._send(200, {"status": "ok" if embedder.loaded else "starting", **metrics})
            elif self.path == "/metrics":
                self._send(200, embedder.metrics())
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):  # noqa: N802
            if self.path != "/embed":
                self._send(404, {"error": "not_found"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_BODY_BYTES:
                self._send(413, {"error": "payload_too_large"})
                return
            try:
                raw = self.rfile.read(length)
                payload = json.loads(raw.decode("utf-8"))
                texts, batch_size, max_length = _validate_embed_request(payload)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                self._send(422, {"error": "invalid_request"})
                return
            try:
                result = embedder.encode(texts, batch_size=batch_size, max_length=max_length)
            except EmbeddingOOMError:
                self._send(503, {"error": "embedding_oom"})
                return
            except EmbeddingBackendError as exc:
                self._send(503, {"error": exc.code.lower()})
                return
            self._send(200, {
                "vectors": [list(v) for v in result.vectors],
                "model": result.model,
                "dim": result.dim,
                "device": result.device,
                "fp16": result.fp16,
                "elapsed_ms": result.elapsed_ms,
                "metrics": result.metrics,
            })

    return Handler


def main() -> None:
    model_path = os.environ.get("EMBED_MODEL_PATH", str(ROOT / "embedding" / "bge-m3"))
    embedder = BgeM3Embedder(
        model_path,
        model_name=os.environ.get("EMBED_MODEL", "BAAI/bge-m3"),
        device=os.environ.get("EMBED_DEVICE", "auto"),
        fp16=os.environ.get("EMBED_FP16", "1") != "0",
    )
    embedder.load()
    host = os.environ.get("EMBED_HOST", "127.0.0.1")
    port = int(os.environ.get("EMBED_PORT", "8091"))
    server = ThreadingHTTPServer((host, port), make_handler(embedder))
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
