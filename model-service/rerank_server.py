"""Isolated optional BGE reranker GPU service (stdlib HTTP)."""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_module_path = ROOT / "backend" / "app" / "rag" / "bge_reranker.py"
_spec = importlib.util.spec_from_file_location("cm_bge_reranker", _module_path)
assert _spec is not None and _spec.loader is not None
_bge = importlib.util.module_from_spec(_spec)
sys.modules["cm_bge_reranker"] = _bge
_spec.loader.exec_module(_bge)
MAX_RERANK_DOCUMENTS = _bge.MAX_RERANK_DOCUMENTS
BgeReranker = _bge.BgeReranker
RerankerBackendError = _bge.RerankerBackendError
RerankerOOMError = _bge.RerankerOOMError

MAX_BODY_BYTES = 512 * 1024


def _validate_rerank_request(payload: object) -> tuple[str, list[str]]:
    if not isinstance(payload, dict):
        raise ValueError("body must be an object")
    query = payload.get("query")
    if not isinstance(query, str) or not query.strip() or len(query) > 1000:
        raise ValueError("query is invalid")
    documents = payload.get("documents")
    if not isinstance(documents, list) or not 1 <= len(documents) <= MAX_RERANK_DOCUMENTS:
        raise ValueError("documents must contain 1..10 strings")
    if any(
        not isinstance(doc, str) or not doc.strip() or len(doc) > 4000
        for doc in documents
    ):
        raise ValueError("documents entries are invalid")
    return query, documents


def make_handler(reranker: BgeReranker):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CommerceMindRerank/2.6.1"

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
                metrics = reranker.metrics()
                self._send(
                    200,
                    {
                        "status": "ok" if reranker.loaded else "starting",
                        **metrics,
                    },
                )
            elif self.path == "/metrics":
                self._send(200, reranker.metrics())
            else:
                self._send(404, {"error": "not_found"})

        def do_POST(self):  # noqa: N802
            if self.path == "/rerank/unload":
                self._send(200, reranker.unload())
                return
            if self.path != "/rerank":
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
                query, documents = _validate_rerank_request(payload)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                self._send(422, {"error": "invalid_request"})
                return
            try:
                result = reranker.score(query, documents)
            except RerankerOOMError:
                self._send(503, {"error": "rerank_oom"})
                return
            except RerankerBackendError as exc:
                self._send(503, {"error": exc.code.lower()})
                return
            self._send(
                200,
                {
                    "scores": list(result.scores),
                    "model": result.model,
                    "device": result.device,
                    "fp16": result.fp16,
                    "elapsed_ms": result.elapsed_ms,
                    "metrics": result.metrics,
                },
            )

    return Handler


def main() -> None:
    model_path = os.environ.get(
        "RERANK_MODEL_PATH", str(ROOT / "reranker" / "bge-reranker-large")
    )
    reranker = BgeReranker(
        model_path,
        model_name=os.environ.get("RERANK_MODEL", "BAAI/bge-reranker-large"),
        device=os.environ.get("RERANK_DEVICE", "auto"),
        fp16=os.environ.get("RERANK_FP16", "1") != "0",
    )
    reranker.load()
    host = os.environ.get("RERANK_HOST", "127.0.0.1")
    port = int(os.environ.get("RERANK_PORT", "8092"))
    server = ThreadingHTTPServer((host, port), make_handler(reranker))
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
