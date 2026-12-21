"""OTLP trace parsing, redaction, dataset validation and append-only storage.

The Span Writer never uses the business ``cm_app`` engine. It owns a small
psycopg async pool connected with the least-privilege ``cm_span_writer`` role,
which may only SELECT/INSERT ``observe.spans``.
"""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from google.protobuf import json_format
from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
)
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.core.config import Settings

_TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|secret|token|authorization|cookie|api[_-]?key|credential|"
    r"private[_-]?key|session|address|phone|e-mail|email|prompt|message|content|"
    r"reply[_-]?text|conversation|raw[_-]?payload|tool[_-]?input|tool[_-]?output)",
    re.IGNORECASE,
)
_REDACTED = "[REDACTED]"
_MAX_STRING_LEN = 512
_MAX_COLLECTION_ITEMS = 64
_MAX_SPANS_PER_REQUEST = 1000
_MAX_NAME_LEN = 512
_OTLP_KIND = {
    0: "UNSPECIFIED",
    1: "INTERNAL",
    2: "SERVER",
    3: "CLIENT",
    4: "PRODUCER",
    5: "CONSUMER",
}
_OTLP_STATUS = {
    0: "UNSET",
    1: "OK",
    2: "ERROR",
}

_WRITER_ROLE_HINT = "cm_span_writer"


class SpanPayloadError(ValueError):
    """OTLP payload is malformed or exceeds validation limits."""

    code = "INVALID_OTLP_PAYLOAD"


@dataclass(frozen=True)
class SpanRecord:
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    start_time: datetime
    end_time: datetime
    start_time_unix_nano: int
    end_time_unix_nano: int
    duration_ms: float
    status_code: str
    status_message: str
    service_name: str
    scope_name: str | None
    scope_version: str | None
    tenant_id: str | None
    run_id: str | None
    attributes: dict[str, Any]
    resource: dict[str, Any]
    events: list[dict[str, Any]]
    links: list[dict[str, Any]]

    def as_db_row(self) -> tuple[Any, ...]:
        return (
            self.trace_id,
            self.span_id,
            self.parent_span_id,
            self.name,
            self.kind,
            self.start_time,
            self.end_time,
            self.start_time_unix_nano,
            self.end_time_unix_nano,
            self.duration_ms,
            self.status_code,
            self.status_message,
            self.service_name,
            self.scope_name,
            self.scope_version,
            self.tenant_id,
            self.run_id,
            json.dumps(self.attributes, ensure_ascii=False, separators=(",", ":")),
            json.dumps(self.resource, ensure_ascii=False, separators=(",", ":")),
            json.dumps(self.events, ensure_ascii=False, separators=(",", ":")),
            json.dumps(self.links, ensure_ascii=False, separators=(",", ":")),
        )


def _sanitize_key(key: str) -> str:
    return key[:128]


def redact_value(value: Any, *, depth: int = 0) -> Any:
    """Bound telemetry size and redact conversation/credential fields."""
    if depth > 4:
        return "[TRUNCATED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return f"[bytes:{len(value)}]"
    if isinstance(value, str):
        return value[:_MAX_STRING_LEN] + (
            "…" if len(value) > _MAX_STRING_LEN else ""
        )
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= _MAX_COLLECTION_ITEMS:
                break
            key_text = _sanitize_key(str(key))
            if _SENSITIVE_KEY_RE.search(key_text):
                result[key_text] = _REDACTED
            else:
                result[key_text] = redact_value(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [
            redact_value(item, depth=depth + 1)
            for item in list(value)[:_MAX_COLLECTION_ITEMS]
        ]
    return redact_value(str(value), depth=depth + 1)


def sanitize_attributes(attributes: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for index, (key, value) in enumerate(attributes.items()):
        if index >= _MAX_COLLECTION_ITEMS:
            break
        key_text = _sanitize_key(str(key))
        if _SENSITIVE_KEY_RE.search(key_text):
            result[key_text] = _REDACTED
        else:
            result[key_text] = redact_value(value)
    return result


def _any_value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind == "string_value":
        return value.string_value
    if kind == "bool_value":
        return bool(value.bool_value)
    if kind == "int_value":
        return int(value.int_value)
    if kind == "double_value":
        return float(value.double_value)
    if kind == "array_value":
        return [_any_value(item) for item in value.array_value.values]
    if kind == "kvlist_value":
        return {
            str(item.key): _any_value(item.value)
            for item in value.kvlist_value.values
        }
    if kind == "bytes_value":
        return base64.b64encode(value.bytes_value).decode("ascii")
    return None


def _attrs_to_dict(attributes: Any) -> dict[str, Any]:
    return {str(item.key): _any_value(item.value) for item in attributes}


def _ns_to_datetime(unix_nano: int) -> datetime:
    seconds, nanos = divmod(int(unix_nano), 1_000_000_000)
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).replace(
            microsecond=nanos // 1000
        )
    except (OverflowError, OSError, ValueError):
        raise SpanPayloadError("span timestamp is out of range") from None


def _hex_field(value: bytes, *, field: str, expected_bytes: int) -> str:
    if not isinstance(value, (bytes, bytearray)) or len(value) != expected_bytes:
        raise SpanPayloadError(f"{field} must be {expected_bytes * 2} hex characters")
    return bytes(value).hex()


def _optional_hex(value: bytes, *, field: str, expected_bytes: int) -> str | None:
    if not value:
        return None
    return _hex_field(value, field=field, expected_bytes=expected_bytes)


def _normalize_trace_id(value: Any) -> str:
    text = str(value).lower()
    if not _TRACE_ID_RE.fullmatch(text):
        raise SpanPayloadError("trace_id must be 32 lowercase hex characters")
    return text


def _normalize_span_id(value: Any) -> str:
    text = str(value).lower()
    if not _SPAN_ID_RE.fullmatch(text):
        raise SpanPayloadError("span_id must be 16 lowercase hex characters")
    return text


def _extract_tenant_and_run(
    attributes: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    tenant_raw = attributes.get("cm.tenant_id", attributes.get("tenant_id"))
    tenant_id: str | None = None
    if isinstance(tenant_raw, str):
        try:
            tenant_id = str(UUID(tenant_raw))
        except ValueError:
            tenant_id = None
    run_raw = attributes.get("cm.run_id", attributes.get("run_id"))
    run_id: str | None = None
    if isinstance(run_raw, str) and 1 <= len(run_raw) <= 128:
        run_id = run_raw
    return tenant_id, run_id


def _span_record(
    span: Any,
    *,
    resource_attributes: Mapping[str, Any],
    scope_name: str | None,
    scope_version: str | None,
) -> SpanRecord:
    trace_id = _hex_field(span.trace_id, field="traceId", expected_bytes=16)
    span_id = _hex_field(span.span_id, field="spanId", expected_bytes=8)
    parent_span_id = _optional_hex(
        span.parent_span_id, field="parentSpanId", expected_bytes=8
    )
    name = str(span.name)
    if not name or len(name) > _MAX_NAME_LEN:
        raise SpanPayloadError("span name is empty or too long")
    start_ns = int(span.start_time_unix_nano)
    end_ns = int(span.end_time_unix_nano)
    if start_ns <= 0 or end_ns < start_ns:
        raise SpanPayloadError("span timestamps are invalid")
    start_time = _ns_to_datetime(start_ns)
    end_time = _ns_to_datetime(end_ns)
    raw_attributes = _attrs_to_dict(span.attributes)
    resource_sanitized = sanitize_attributes(resource_attributes)
    attributes = sanitize_attributes(raw_attributes)
    service_name = str(
        resource_attributes.get("service.name")
        or resource_resource_fallback(resource_attributes)
        or "unknown"
    )[:255]
    tenant_id, run_id = _extract_tenant_and_run(raw_attributes)

    events: list[dict[str, Any]] = []
    for event in span.events:
        events.append(
            {
                "name": str(event.name)[:512],
                "timeUnixNano": int(event.time_unix_nano),
                "attributes": sanitize_attributes(_attrs_to_dict(event.attributes)),
                "droppedAttributesCount": int(event.dropped_attributes_count),
            }
        )
    links: list[dict[str, Any]] = []
    for link in span.links:
        links.append(
            {
                "traceId": _hex_field(link.trace_id, field="link.traceId", expected_bytes=16)
                if link.trace_id
                else "",
                "spanId": _hex_field(link.span_id, field="link.spanId", expected_bytes=8)
                if link.span_id
                else "",
                "attributes": sanitize_attributes(_attrs_to_dict(link.attributes)),
                "droppedAttributesCount": int(link.dropped_attributes_count),
            }
        )

    status_code = _OTLP_STATUS.get(int(span.status.code), "UNSET")
    status_message = str(span.status.message)[:512]
    kind = _OTLP_KIND.get(int(span.kind), "UNSPECIFIED")
    return SpanRecord(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        name=name,
        kind=kind,
        start_time=start_time,
        end_time=end_time,
        start_time_unix_nano=start_ns,
        end_time_unix_nano=end_ns,
        duration_ms=round((end_ns - start_ns) / 1_000_000.0, 6),
        status_code=status_code,
        status_message=status_message,
        service_name=service_name,
        scope_name=scope_name[:255] if scope_name else None,
        scope_version=scope_version[:255] if scope_version else None,
        tenant_id=tenant_id,
        run_id=run_id,
        attributes=attributes,
        resource=resource_sanitized,
        events=events,
        links=links,
    )


def resource_resource_fallback(resource_attributes: Mapping[str, Any]) -> str | None:
    value = resource_attributes.get("service.name")
    return str(value) if isinstance(value, str) and value.strip() else None


def _otlp_json_bytes(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise SpanPayloadError(f"{field} must be a hex string")
    try:
        return base64.b64encode(bytes.fromhex(value)).decode("ascii")
    except ValueError:
        raise SpanPayloadError(f"{field} must be a hex string") from None


def _normalize_otlp_json_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """OTLP JSON uses hex ids while protobuf JSON expects base64 bytes."""
    normalized = json.loads(json.dumps(raw))
    resource_spans = normalized.get("resourceSpans")
    if not isinstance(resource_spans, list):
        return normalized
    for resource_span in resource_spans:
        if not isinstance(resource_span, dict):
            continue
        scope_spans = resource_span.get("scopeSpans")
        if not isinstance(scope_spans, list):
            continue
        for scope_span in scope_spans:
            if not isinstance(scope_span, dict):
                continue
            spans = scope_span.get("spans")
            if not isinstance(spans, list):
                continue
            for span in spans:
                if not isinstance(span, dict):
                    continue
                for field in ("traceId", "spanId", "parentSpanId"):
                    if field in span and span[field]:
                        span[field] = _otlp_json_bytes(span[field], field)
                links = span.get("links")
                if isinstance(links, list):
                    for link in links:
                        if isinstance(link, dict):
                            for field in ("traceId", "spanId"):
                                if field in link and link[field]:
                                    link[field] = _otlp_json_bytes(link[field], field)
    return normalized


def parse_otlp_request(body: bytes, content_type: str | None) -> list[SpanRecord]:
    """Parse OTLP/HTTP protobuf or JSON trace export into validated records."""
    if not body:
        raise SpanPayloadError("empty OTLP payload")
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    request = ExportTraceServiceRequest()
    if media_type in (
        "application/x-protobuf",
        "application/protobuf",
        "application/octet-stream",
        "",
    ):
        try:
            request.ParseFromString(body)
        except DecodeError:
            raise SpanPayloadError("invalid OTLP protobuf payload") from None
    elif media_type == "application/json" or media_type.endswith("+json"):
        try:
            raw = json.loads(body.decode("utf-8"))
            if not isinstance(raw, dict):
                raise SpanPayloadError("OTLP JSON payload must be an object")
            json_format.ParseDict(
                _normalize_otlp_json_payload(raw),
                request,
                ignore_unknown_fields=True,
            )
        except SpanPayloadError:
            raise
        except (UnicodeDecodeError, ValueError, json_format.ParseError):
            raise SpanPayloadError("invalid OTLP JSON payload") from None
    else:
        raise SpanPayloadError("unsupported OTLP content type")

    records: list[SpanRecord] = []
    for resource_span in request.resource_spans:
        resource_attributes = _attrs_to_dict(resource_span.resource.attributes)
        for scope_span in resource_span.scope_spans:
            scope = scope_span.scope
            for span in scope_span.spans:
                records.append(
                    _span_record(
                        span,
                        resource_attributes=resource_attributes,
                        scope_name=scope.name or None,
                        scope_version=scope.version or None,
                    )
                )
                if len(records) > _MAX_SPANS_PER_REQUEST:
                    raise SpanPayloadError("too many spans in one OTLP request")
    return records


def create_span_writer_pool(settings: Settings) -> AsyncConnectionPool:
    """Create (but do not open) the dedicated Span Writer psycopg pool."""
    if not settings.span_writer_db_password.get_secret_value():
        raise ValueError("SPAN_WRITER_DB_PASSWORD is required for the Span Writer")
    if not (
        1
        <= settings.span_writer_pool_min_size
        <= settings.span_writer_pool_max_size
        <= 4
    ):
        raise ValueError("span writer pool must satisfy 1 <= min <= max <= 4")
    conninfo = settings.span_writer_conninfo()
    kwargs = {
        "autocommit": True,
        "row_factory": dict_row,
        "prepare_threshold": 0,
        "connect_timeout": settings.span_writer_connect_timeout_sec,
    }
    return AsyncConnectionPool(
        conninfo=conninfo,
        min_size=settings.span_writer_pool_min_size,
        max_size=settings.span_writer_pool_max_size,
        kwargs=kwargs,
        open=False,
        timeout=settings.span_writer_pool_timeout_sec,
        name="cm_span_writer_pool",
    )


_INSERT_SQL = """
INSERT INTO observe.spans (
    trace_id, span_id, parent_span_id, name, kind,
    start_time, end_time, start_time_unix_nano, end_time_unix_nano, duration_ms,
    status_code, status_message, service_name, scope_name, scope_version,
    tenant_id, run_id, attributes, resource, events, links
) VALUES (
    %s, %s, %s, %s, %s,
    %s, %s, %s, %s, %s,
    %s, %s, %s, %s, %s,
    %s::uuid, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s::jsonb
)
ON CONFLICT (start_time, trace_id, span_id) DO NOTHING
"""


def _row_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            result[key] = value.isoformat()
        elif isinstance(value, UUID):
            result[key] = str(value)
        else:
            result[key] = value
    return result


class SpanStore:
    """Append/read helper bound to one dedicated writer/query pool."""

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    async def insert_spans(self, spans: list[SpanRecord]) -> int:
        """Insert append-only spans; returns count of newly inserted rows."""
        if not spans:
            return 0
        inserted = 0
        async with self._pool.connection() as conn:
            async with conn.cursor() as cursor:
                for span in spans:
                    await cursor.execute(_INSERT_SQL, span.as_db_row())
                    if cursor.rowcount and cursor.rowcount > 0:
                        inserted += 1
        return inserted

    async def get_trace(self, trace_id: str) -> list[dict[str, Any]]:
        normalized = _normalize_trace_id(trace_id)
        async with self._pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    "SELECT trace_id, span_id, parent_span_id, name, kind, "
                    "start_time, end_time, duration_ms, status_code, status_message, "
                    "service_name, scope_name, scope_version, tenant_id, run_id, "
                    "attributes, resource, events, links, ingested_at "
                    "FROM observe.spans WHERE trace_id = %s "
                    "ORDER BY start_time ASC, span_id ASC",
                    (normalized,),
                )
                rows = await cursor.fetchall()
        return [_row_to_dict(row) for row in rows]

    async def list_recent(self, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), 500))
        async with self._pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute(
                    "SELECT trace_id, span_id, parent_span_id, name, kind, "
                    "start_time, end_time, duration_ms, status_code, service_name, "
                    "tenant_id, run_id, attributes, ingested_at "
                    "FROM observe.spans ORDER BY start_time DESC, span_id ASC "
                    "LIMIT %s",
                    (bounded,),
                )
                rows = await cursor.fetchall()
        return [_row_to_dict(row) for row in rows]

    async def count(self) -> int:
        async with self._pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cursor:
                await cursor.execute("SELECT count(*) AS count FROM observe.spans")
                row = await cursor.fetchone()
        return int(row["count"]) if row else 0
