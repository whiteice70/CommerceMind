"""Optional API-side OpenTelemetry SDK instrumentation.

Default ``TELEMETRY_ENABLED=false`` so local/unit runs never attempt network
export. When enabled, spans go to the OTel Collector OTLP/HTTP endpoint and
then to the standalone Span Writer. Export is asynchronous and bounded; a
collector/writer outage cannot block or fail business requests.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Iterator

from app.core.config import Settings

logger = logging.getLogger(__name__)


class ApiTelemetry:
    def __init__(self, settings: Settings) -> None:
        self.enabled = False
        self._tracer: Any = None
        self._provider: Any = None
        self.endpoint = settings.otel_exporter_otlp_endpoint.rstrip("/")
        self.timeout_sec = float(settings.otel_exporter_timeout_sec)
        if not settings.telemetry_enabled:
            return
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )
            from opentelemetry.sdk.resources import (
                SERVICE_NAME,
                SERVICE_VERSION,
                Resource,
            )
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            resource = Resource.create(
                {
                    SERVICE_NAME: settings.otel_service_name,
                    SERVICE_VERSION: settings.app_version,
                }
            )
            provider = TracerProvider(resource=resource)
            import requests

            # Internal Collector endpoint must not be routed through an
            # ambient HTTP_PROXY on developer machines.
            session = requests.Session()
            session.trust_env = False
            exporter = OTLPSpanExporter(
                endpoint=f"{self.endpoint}/v1/traces",
                timeout=self.timeout_sec,
                session=session,
            )
            processor = BatchSpanProcessor(
                exporter,
                max_queue_size=512,
                max_export_batch_size=128,
                schedule_delay_millis=200,
                export_timeout_millis=max(100, int(self.timeout_sec * 1000)),
            )
            provider.add_span_processor(processor)
            self._provider = provider
            self._tracer = provider.get_tracer(
                "commercemind.api", settings.app_version
            )
            self.enabled = True
        except Exception as exc:  # noqa: BLE001 - telemetry must never break API
            logger.warning("API telemetry disabled after setup error: %s", type(exc).__name__)
            self._provider = None
            self._tracer = None
            self.enabled = False

    @contextmanager
    def server_span(
        self,
        *,
        method: str,
        path: str,
        request_id: str | None = None,
    ) -> Iterator[Any]:
        if not self.enabled or self._tracer is None:
            yield None
            return
        from opentelemetry.trace import SpanKind

        attributes: dict[str, Any] = {
            "http.request.method": method,
            "url.path": path[:512],
        }
        if request_id:
            attributes["cm.request_id"] = request_id[:64]
        with self._tracer.start_as_current_span(
            f"{method} {path[:200]}",
            kind=SpanKind.SERVER,
            attributes=attributes,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            yield span

    def set_http_result(
        self,
        span: Any,
        *,
        method: str,
        route_path: str | None,
        status_code: int,
    ) -> None:
        if not self.enabled or span is None:
            return
        try:
            from opentelemetry.trace import Status, StatusCode

            span.set_attribute("http.response.status_code", int(status_code))
            if route_path:
                span.set_attribute("http.route", route_path[:512])
                span.update_name(f"{method} {route_path[:200]}")
            if status_code >= 500:
                span.set_status(Status(StatusCode.ERROR))
        except Exception:  # noqa: BLE001
            pass

    def shutdown(self) -> None:
        provider = self._provider
        self._provider = None
        self._tracer = None
        self.enabled = False
        if provider is not None:
            try:
                provider.shutdown()
            except Exception:  # noqa: BLE001
                pass
