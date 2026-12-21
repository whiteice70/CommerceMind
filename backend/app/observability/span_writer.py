"""Standalone OTLP/HTTP Span Writer with a bounded queue and own DB pool.

Pipeline: OTel SDK -> OTel Collector -> this OTLP HTTP receiver -> PostgreSQL
``observe.spans``. It intentionally has no dependency on the business
``cm_app`` engine, so a Writer or database problem cannot consume or block the
business request pool. Overload is rejected through OTLP partial success and
counted in memory-only stats.
"""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceResponse,
)

from app.api.errors import error_response, install_error_handlers
from app.core.config import Settings, get_settings
from app.observability.spans import (
    SpanPayloadError,
    SpanRecord,
    SpanStore,
    create_span_writer_pool,
    parse_otlp_request,
)

logger = logging.getLogger(__name__)
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class SpanWriterStartupError(RuntimeError):
    """The dedicated writer pool could not be opened."""


class SpanWriterRuntime:
    """Bounded in-memory queue + batch worker + dedicated psycopg pool."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._pool = create_span_writer_pool(settings)
        self._store = SpanStore(self._pool)
        self._queue: asyncio.Queue[SpanRecord] = asyncio.Queue(
            maxsize=settings.span_writer_queue_size
        )
        self._worker_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._stats: dict[str, int] = {
            "received_spans": 0,
            "enqueued_spans": 0,
            "queue_rejected_spans": 0,
            "dropped_spans": 0,
            "persisted_spans": 0,
            "duplicate_spans": 0,
            "processed_spans": 0,
            "failed_spans": 0,
            "write_failures": 0,
            "batches_written": 0,
        }

    async def start(self) -> None:
        try:
            await self._pool.open(
                wait=True, timeout=float(self.settings.span_writer_pool_timeout_sec)
            )
        except Exception:
            try:
                await self._pool.close()
            except Exception:
                pass
            raise SpanWriterStartupError("span writer database pool unavailable") from None
        self._stopping = False
        self._worker_task = asyncio.create_task(
            self._worker_loop(), name="cm-span-writer"
        )

    async def stop(self) -> None:
        self._stopping = True
        task = self._worker_task
        self._worker_task = None
        if task is not None:
            try:
                await asyncio.wait_for(
                    task,
                    timeout=max(
                        2.0, float(self.settings.span_writer_flush_interval_sec) * 10
                    ),
                )
            except asyncio.TimeoutError:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self._pool.close()
        except Exception:
            pass

    def accept(self, spans: list[SpanRecord]) -> tuple[int, int]:
        """Non-blocking enqueue. Returns (accepted, rejected/writer-partial)."""
        accepted = 0
        rejected = 0
        for span in spans:
            self._stats["received_spans"] += 1
            try:
                self._queue.put_nowait(span)
            except asyncio.QueueFull:
                rejected += 1
                self._stats["queue_rejected_spans"] += 1
                self._stats["dropped_spans"] += 1
            else:
                accepted += 1
                self._stats["enqueued_spans"] += 1
        return accepted, rejected

    async def _persist_batch(self, batch: list[SpanRecord]) -> None:
        try:
            inserted = await self._store.insert_spans(batch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._stats["write_failures"] += 1
            self._stats["failed_spans"] += len(batch)
            self._stats["dropped_spans"] += len(batch)
            logger.warning(
                "span writer batch dropped: count=%d error_type=%s",
                len(batch),
                type(exc).__name__,
            )
        else:
            self._stats["processed_spans"] += len(batch)
            self._stats["persisted_spans"] += int(inserted)
            self._stats["duplicate_spans"] += len(batch) - int(inserted)
            self._stats["batches_written"] += 1

    async def _worker_loop(self) -> None:
        batch_size = int(self.settings.span_writer_batch_size)
        flush_interval = float(self.settings.span_writer_flush_interval_sec)
        while True:
            try:
                first = await asyncio.wait_for(
                    self._queue.get(), timeout=flush_interval
                )
            except asyncio.TimeoutError:
                if self._stopping and self._queue.empty():
                    return
                continue
            batch = [first]
            try:
                while len(batch) < batch_size:
                    try:
                        batch.append(self._queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                await self._persist_batch(batch)
            finally:
                for _ in batch:
                    self._queue.task_done()

    async def ping(self) -> bool:
        try:
            async with self._pool.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    def stats_snapshot(self) -> dict[str, Any]:
        stats = dict(self._stats)
        stats["queue_depth"] = self._queue.qsize()
        stats["queue_capacity"] = int(self.settings.span_writer_queue_size)
        stats["batch_size"] = int(self.settings.span_writer_batch_size)
        stats["worker_running"] = bool(
            self._worker_task is not None and not self._worker_task.done()
        )
        return stats


def create_span_writer_app(settings: Settings | None = None) -> FastAPI:
    active_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime = SpanWriterRuntime(active_settings)
        await runtime.start()
        app.state.span_writer = runtime
        try:
            yield
        finally:
            await runtime.stop()

    app = FastAPI(
        title="CommerceMind Span Writer",
        version=active_settings.app_version,
        lifespan=lifespan,
    )
    install_error_handlers(app)

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = (
            incoming if _REQUEST_ID_PATTERN.fullmatch(incoming) else uuid4().hex
        )
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready(request: Request) -> JSONResponse:
        runtime: SpanWriterRuntime = request.app.state.span_writer
        if await runtime.ping():
            return JSONResponse(
                status_code=200,
                content={"status": "ready"},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready"},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/internal/stats")
    async def stats(request: Request) -> JSONResponse:
        runtime: SpanWriterRuntime = request.app.state.span_writer
        return JSONResponse(
            status_code=200,
            content=runtime.stats_snapshot(),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/v1/traces")
    async def ingest_traces(request: Request):
        runtime: SpanWriterRuntime = request.app.state.span_writer
        body = await request.body()
        if len(body) > int(active_settings.span_writer_max_body_bytes):
            return error_response(
                request,
                status_code=413,
                code="SPAN_PAYLOAD_TOO_LARGE",
                message="OTLP span payload过大",
                retryable=False,
            )
        content_type = request.headers.get("content-type", "")
        try:
            spans = parse_otlp_request(body, content_type)
        except SpanPayloadError:
            return error_response(
                request,
                status_code=400,
                code="INVALID_OTLP_PAYLOAD",
                message="OTLP Span 负载不合法",
                retryable=False,
            )
        _accepted, rejected = runtime.accept(spans)
        accept_header = request.headers.get("accept", "").lower()
        media_type = content_type.split(";", 1)[0].strip().lower()
        use_json = media_type == "application/json" or (
            "application/json" in accept_header
            and "protobuf" not in accept_header
        )
        if use_json:
            content: dict[str, Any] = {}
            if rejected:
                content["partialSuccess"] = {
                    "rejectedSpans": rejected,
                    "errorMessage": "span writer queue full",
                }
            return JSONResponse(
                status_code=200, content=content, headers={"Cache-Control": "no-store"}
            )
        response = ExportTraceServiceResponse()
        if rejected:
            response.partial_success.rejected_spans = rejected
            response.partial_success.error_message = "span writer queue full"
        return Response(
            content=response.SerializeToString(),
            media_type="application/x-protobuf",
            headers={"Cache-Control": "no-store"},
        )

    return app
