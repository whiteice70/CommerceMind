from __future__ import annotations

import json
import secrets
from uuid import uuid4

import pytest
from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from opentelemetry.proto.common.v1.common_pb2 import (
    AnyValue,
    InstrumentationScope,
    KeyValue,
)
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import (
    ResourceSpans,
    ScopeSpans,
    Span,
    Status,
)

from app.core.config import Settings
from app.observability import SpanPayloadError, parse_otlp_request
from app.observability.spans import redact_value, sanitize_attributes
from app.observability.span_writer import SpanWriterRuntime
from app.observability.telemetry import ApiTelemetry
from pydantic import SecretStr


def _string_value(value: str) -> AnyValue:
    return AnyValue(string_value=value)


def _kv(key: str, value: str | int) -> KeyValue:
    if isinstance(value, int):
        return KeyValue(key=key, value=AnyValue(int_value=value))
    return KeyValue(key=key, value=_string_value(value))


def _trace_request(*, trace_id: bytes, bad_timestamp: bool = False) -> ExportTraceServiceRequest:
    tenant_id = str(uuid4())
    start_ns = 1_766_000_000_000_000_000
    end_ns = start_ns + 25_000_000  # 25ms
    parent_span_id = bytes.fromhex("1111111111111111")
    child_span_id = bytes.fromhex("2222222222222222")
    long_text = "x" * 700
    span_parent = Span(
        trace_id=trace_id,
        span_id=parent_span_id,
        name="chat.turn",
        kind=Span.SPAN_KIND_SERVER,
        start_time_unix_nano=start_ns,
        end_time_unix_nano=end_ns,
        attributes=[
            _kv("cm.tenant_id", tenant_id),
            _kv("cm.run_id", "run-123"),
            _kv("password", "raw-password-should-not-persist"),
            _kv("tool_output", "private tool output"),
            _kv("attempt", 2),
            _kv("long_text", long_text),
        ],
        status=Status(code=Status.STATUS_CODE_OK, message="ok"),
    )
    span_child = Span(
        trace_id=trace_id,
        span_id=child_span_id,
        parent_span_id=parent_span_id,
        name="catalog.search",
        kind=Span.SPAN_KIND_CLIENT,
        start_time_unix_nano=start_ns + 1_000_000,
        end_time_unix_nano=start_ns + 6_000_000 if not bad_timestamp else start_ns - 1,
        attributes=[_kv("limit", 5)],
        events=[
            Span.Event(
                name="cache.miss",
                time_unix_nano=start_ns + 2_000_000,
                attributes=[_kv("api_key", "unit-event-secret")],
            )
        ],
        status=Status(code=Status.STATUS_CODE_ERROR, message="boom"),
    )
    scope = InstrumentationScope(name="test.scope", version="1.2.3")
    return ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(
                    attributes=[
                        KeyValue(
                            key="service.name",
                            value=_string_value("commercemind-api"),
                        )
                    ]
                ),
                scope_spans=[
                    ScopeSpans(scope=scope, spans=[span_parent, span_child])
                ],
            )
        ]
    )


def test_parse_protobuf_extracts_fields_and_redacts_sensitive_attributes():
    trace_id = bytes.fromhex("a" * 32)
    request = _trace_request(trace_id=trace_id)
    records = parse_otlp_request(
        request.SerializeToString(), "application/x-protobuf"
    )
    assert len(records) == 2
    parent, child = records
    assert parent.trace_id == "a" * 32
    assert parent.span_id == "1" * 16
    assert parent.parent_span_id is None
    assert parent.kind == "SERVER"
    assert parent.status_code == "OK"
    assert parent.service_name == "commercemind-api"
    assert parent.scope_name == "test.scope" and parent.scope_version == "1.2.3"
    assert parent.duration_ms == pytest.approx(25.0)
    assert parent.run_id == "run-123"
    assert parent.tenant_id is not None
    assert parent.attributes["password"] == "[REDACTED]"
    assert parent.attributes["tool_output"] == "[REDACTED]"
    assert parent.attributes["attempt"] == 2
    assert len(parent.attributes["long_text"]) == 513  # 512 + ellipsis
    assert child.parent_span_id == "1" * 16
    assert child.kind == "CLIENT"
    assert child.status_code == "ERROR"
    assert child.status_message == "boom"
    assert child.events[0]["attributes"]["api_key"] == "[REDACTED]"
    dumped = json.dumps([r.as_db_row() for r in records], ensure_ascii=False, default=str)
    assert "raw-password-should-not-persist" not in dumped
    assert "private tool output" not in dumped
    assert "unit-event-secret" not in dumped


def test_parse_otlp_json_accepts_camel_case_and_duplicate_shape():
    trace_id = "b" * 32
    payload = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "json-svc"}}
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "manual", "version": "0.1"},
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": "c" * 16,
                                "name": "JSON span",
                                "kind": 1,
                                "startTimeUnixNano": "1766000000000000000",
                                "endTimeUnixNano": "1766000000500000000",
                                "attributes": [
                                    {"key": "tenant_id", "value": {"stringValue": str(uuid4())}},
                                    {"key": "authorization", "value": {"stringValue": "Bearer secret"}},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]
    }
    records = parse_otlp_request(
        json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8"
    )
    assert len(records) == 1
    record = records[0]
    assert record.trace_id == trace_id
    assert record.name == "JSON span"
    assert record.kind == "INTERNAL"
    assert record.service_name == "json-svc"
    assert record.duration_ms == pytest.approx(500.0)
    assert record.attributes["authorization"] == "[REDACTED]"


def test_parse_otlp_rejects_malformed_timestamps_ids_and_media_types():
    trace_id = bytes.fromhex("d" * 32)
    bad_time = _trace_request(trace_id=trace_id, bad_timestamp=True)
    with pytest.raises(SpanPayloadError):
        parse_otlp_request(bad_time.SerializeToString(), "application/x-protobuf")

    bad_trace = _trace_request(trace_id=b"\x01" * 8)
    with pytest.raises(SpanPayloadError):
        parse_otlp_request(bad_trace.SerializeToString(), "application/x-protobuf")

    with pytest.raises(SpanPayloadError):
        parse_otlp_request(b"", "application/json")
    with pytest.raises(SpanPayloadError):
        parse_otlp_request(b"{}", "text/plain")
    with pytest.raises(SpanPayloadError):
        parse_otlp_request(b"not-json", "application/json")
    with pytest.raises(SpanPayloadError):
        parse_otlp_request(b"\xff\xff", "application/x-protobuf")

    payload = MessageToDict(_trace_request(trace_id=trace_id))
    payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["name"] = ""
    with pytest.raises(SpanPayloadError):
        parse_otlp_request(json.dumps(payload).encode(), "application/json")


def test_redaction_bounds_collections_and_nested_secrets():
    data = {
        "safe": "ok",
        "nested": {"password": "p", "token_value": "t", "items": [1, "a"]},
        "many": list(range(100)),
        "address": "Shanghai Road 1",
    }
    clean = redact_value(data)
    assert clean["safe"] == "ok"
    assert clean["nested"]["password"] == "[REDACTED]"
    assert clean["nested"]["token_value"] == "[REDACTED]"
    assert len(clean["many"]) == 64
    assert clean["address"] == "[REDACTED]"
    attrs = sanitize_attributes({"api_key": "secret", "count": 3})
    assert attrs == {"api_key": "[REDACTED]", "count": 3}


def test_span_writer_runtime_queue_is_bounded_and_non_blocking():
    settings = Settings(
        span_writer_db_password=SecretStr(secrets.token_hex(32)),
        span_writer_queue_size=2,
        span_writer_batch_size=2,
        span_writer_pool_min_size=1,
        span_writer_pool_max_size=2,
    )
    runtime = SpanWriterRuntime(settings)
    records = parse_otlp_request(
        _trace_request(trace_id=bytes.fromhex("e" * 32)).SerializeToString(),
        "application/x-protobuf",
    )
    assert len(records) == 2
    accepted, rejected = runtime.accept(records)
    assert (accepted, rejected) == (2, 0)
    accepted, rejected = runtime.accept(records)
    assert (accepted, rejected) == (0, 2)
    stats = runtime.stats_snapshot()
    assert stats["received_spans"] == 4
    assert stats["enqueued_spans"] == 2
    assert stats["queue_rejected_spans"] == 2
    assert stats["dropped_spans"] == 2
    assert stats["queue_depth"] == 2
    assert stats["queue_capacity"] == 2
    assert stats["worker_running"] is False


def test_telemetry_is_disabled_by_default_and_never_blocks_without_collector():
    disabled = ApiTelemetry(Settings())
    assert disabled.enabled is False
    with disabled.server_span(method="GET", path="/health/live") as span:
        assert span is None
    disabled.set_http_result(None, method="GET", route_path="/health/live", status_code=200)
    disabled.shutdown()

    enabled = ApiTelemetry(
        Settings(
            telemetry_enabled=True,
            otel_exporter_otlp_endpoint="http://127.0.0.1:9",
            otel_exporter_timeout_sec=0.05,
            otel_service_name="commercemind-test",
        )
    )
    try:
        assert enabled.enabled is True
        with enabled.server_span(method="GET", path="/health/live") as span:
            assert span is not None
            enabled.set_http_result(
                span,
                method="GET",
                route_path="/health/live",
                status_code=503,
            )
    finally:
        enabled.shutdown()
