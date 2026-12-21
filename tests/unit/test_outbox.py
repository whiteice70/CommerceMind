from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings
from app.infrastructure import (
    EVENT_SCHEMA_VERSION,
    KafkaConsumerHaltedError,
    KafkaEventConsumer,
    KafkaProducerAdapter,
    OutboxEvent,
    OutboxPublisher,
    OutboxWriter,
    build_event_envelope,
    build_outbox_event,
    create_kafka_producer,
    default_consumer_group,
    encode_event_envelope,
    parse_event_envelope,
    partition_key_for,
    topic_for_event_type,
)
from app.infrastructure.outbox import EventValidationError


def _run(coro):
    if sys.platform == "win32":
        previous = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        try:
            return asyncio.run(coro)
        finally:
            asyncio.set_event_loop_policy(previous)
    return asyncio.run(coro)


def _event(**overrides):
    values = {
        "event_type": "product.updated",
        "tenant_id": uuid4(),
        "entity_id": "P02",
        "source_version": 1,
        "payload": {"sku_id": "P02", "price_minor": 579900},
    }
    values.update(overrides)
    return build_outbox_event(**values)


def test_event_routing_partition_key_and_envelope_roundtrip():
    assert topic_for_event_type("product.updated") == "product.events"
    assert topic_for_event_type("inventory.changed") == "inventory.events"
    assert topic_for_event_type("knowledge.published") == "knowledge.events"
    assert topic_for_event_type("knowledge.withdrawn") == "knowledge.events"
    assert topic_for_event_type("knowledge.deleted") == "knowledge.events"
    assert topic_for_event_type("product.unpublished") == "product.events"
    assert topic_for_event_type("product.deleted") == "product.events"
    assert topic_for_event_type("order.created") == "order.events"
    assert topic_for_event_type("agent.completed") == "agent.completed"
    assert default_consumer_group("product.events") == "cm.product-index"
    assert default_consumer_group("inventory.events") == "cm.inventory-index"
    assert default_consumer_group("knowledge.events") == "cm.knowledge-index"
    with pytest.raises(ValueError):
        default_consumer_group("unknown.topic")

    tenant = uuid4()
    event_id = uuid4()
    occurred = datetime(2026, 12, 21, 13, 5, 0, tzinfo=timezone(timedelta(hours=8)))
    event = _event(
        tenant_id=tenant,
        event_id=event_id,
        occurred_at=occurred,
        source_version=3,
        payload={"sku_id": "P02", "price_minor": 579900, "attributes": {"ram": 32}},
    )
    assert event.event_id == event_id
    assert event.occurred_at == occurred.astimezone(timezone.utc)
    assert partition_key_for(event) == f"{tenant}:product:P02"
    envelope = build_event_envelope(event)
    assert envelope == {
        "schema_version": EVENT_SCHEMA_VERSION,
        "event_id": str(event_id),
        "event_type": "product.updated",
        "tenant_id": str(tenant),
        "entity_type": "product",
        "entity_id": "P02",
        "source_version": 3,
        "occurred_at": "2026-12-21T05:05:00Z",
        "payload": {"sku_id": "P02", "price_minor": 579900, "attributes": {"ram": 32}},
    }
    body = encode_event_envelope(event)
    assert isinstance(body, bytes)
    parsed = parse_event_envelope(body)
    assert parsed == envelope
    assert json.loads(body.decode("utf-8")) == envelope

    # A directly constructed dataclass is normalized with defaults.
    direct = OutboxEvent(
        "inventory.changed", tenant, "P02", 2, {"stock_qty": 3}
    )
    assert isinstance(direct.event_id, type(uuid4()))
    assert direct.occurred_at.tzinfo is not None
    assert direct.payload == {"stock_qty": 3}


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_type": "product.created"},
        {"event_type": ""},
        {"tenant_id": "not-a-uuid"},
        {"entity_id": "../etc"},
        {"entity_id": "tenant:entity"},
        {"entity_id": "x" * 129},
        {"source_version": 0},
        {"source_version": True},
        {"source_version": "1"},
        {"source_version": 2_147_483_648},
        {"payload": []},
        {"payload": "text"},
        {"payload": {"bad": object()}},
        {"payload": {"bad": float("nan")}},
        {"payload": {"blob": "x" * 17_000}},
        {"event_id": "not-a-uuid"},
        {"occurred_at": datetime(2026, 12, 21)},
    ],
)
def test_event_validation_rejects_invalid_values(overrides):
    with pytest.raises(EventValidationError):
        _event(**overrides)


def test_parse_envelope_rejects_tampered_or_unsupported_messages():
    base = build_event_envelope(_event())
    for tampered in (
        "{not-json",
        b"\xff\xfe",
        json.dumps([]),
        json.dumps({**base, "schema_version": 2}),
        json.dumps({**base, "event_type": "product.hacked"}),
        json.dumps({**base, "entity_type": "inventory"}),
        json.dumps({**base, "event_id": "x"}),
        json.dumps({**base, "source_version": 0}),
        json.dumps({**base, "occurred_at": "2026-12-21T00:00:00"}),
        json.dumps({**base, "occurred_at": "not-a-time"}),
        json.dumps({**base, "payload": []}),
        json.dumps({**base, "extra": 1}),
        json.dumps({k: v for k, v in base.items() if k != "payload"}),
    ):
        with pytest.raises(EventValidationError):
            parse_event_envelope(tampered)
    assert parse_event_envelope(json.dumps(base)) == base

    ok = parse_event_envelope(json.dumps({**base, "occurred_at": "2026-12-21T08:00:00+08:00"}))
    assert ok["occurred_at"] == "2026-12-21T00:00:00Z"


def test_outbox_writer_inserts_into_caller_transaction_session():
    class FakeSession:
        def __init__(self) -> None:
            self.executed: list[tuple[str, dict]] = []

        async def execute(self, statement, params):
            self.executed.append((str(statement), dict(params)))
            return None

    async def scenario():
        session = FakeSession()
        occurred = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
        event = _event(occurred_at=occurred)
        returned = await OutboxWriter.enqueue(session, event)
        assert returned == event.event_id
        assert len(session.executed) == 1
        sql, params = session.executed[0]
        assert "INSERT INTO events.outbox" in sql
        assert "CAST(:payload AS jsonb)" in sql
        assert params["event_id"] == event.event_id
        assert params["tenant_id"] == event.tenant_id
        assert params["topic"] == "product.events"
        assert params["event_type"] == "product.updated"
        assert params["entity_type"] == "product"
        assert params["entity_id"] == "P02"
        assert params["source_version"] == 1
        assert params["partition_key"] == f"{event.tenant_id}:product:P02"
        assert json.loads(params["payload"]) == event.payload
        assert params["occurred_at"] == occurred
        assert not hasattr(session, "commit_called")  # writer never commits

    _run(scenario())


def test_kafka_producer_adapter_lifecycle_validation_and_timeout():
    class FakeProducer:
        def __init__(self) -> None:
            self.started = False
            self.stopped = False
            self.sent: list[tuple] = []

        async def start(self) -> None:
            self.started = True

        async def stop(self) -> None:
            self.stopped = True

        async def send_and_wait(self, topic, key=None, value=None):
            self.sent.append((topic, key, value))
            return "meta"

    async def scenario():
        fake = FakeProducer()
        adapter = KafkaProducerAdapter(fake, send_timeout=0.05)
        with pytest.raises(RuntimeError):
            await adapter.send_and_wait("product.events", b"k", b"v")
        await adapter.start()
        await adapter.start()
        assert fake.started and adapter.started
        assert (
            await adapter.send_and_wait("product.events", b"key", b"payload")
            == "meta"
        )
        assert fake.sent == [("product.events", b"key", b"payload")]
        with pytest.raises(ValueError):
            await adapter.send_and_wait("bad topic", b"k", b"v")
        await adapter.stop()
        await adapter.stop()
        assert fake.stopped and not adapter.started
        with pytest.raises(RuntimeError):
            await adapter.send_and_wait("product.events", b"k", b"v")

        class HangingProducer(FakeProducer):
            async def send_and_wait(self, topic, key=None, value=None):
                await asyncio.Event().wait()

        hanging = KafkaProducerAdapter(HangingProducer(), send_timeout=0.05)
        await hanging.start()
        with pytest.raises(asyncio.TimeoutError):
            await hanging.send_and_wait("product.events", b"k", b"v")
        await hanging.stop()

        with pytest.raises(ValueError):
            KafkaProducerAdapter(fake, send_timeout=0)
        with pytest.raises(ValueError):
            KafkaProducerAdapter(fake, send_timeout=-1)

        settings = Settings(
            kafka_bootstrap_servers="kafka:9092, kafka2:9092",
            kafka_client_id="cm-unit",
            kafka_request_timeout_ms=2000,
        )
        producer = create_kafka_producer(settings)
        assert producer is not None
        with pytest.raises(ValueError):
            create_kafka_producer(Settings(kafka_bootstrap_servers=" , "))

    _run(scenario())


class _FakeConsumer:
    def __init__(self, batches, *, fail_commit: bool = False) -> None:
        self._batches = list(batches)
        self.commits: list[dict] = []
        self.started = False
        self.stopped = False
        self.fail_commit = fail_commit
        self.getmany_calls = 0

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def getmany(self, *, timeout_ms=0, max_records=None):
        self.getmany_calls += 1
        return self._batches.pop(0) if self._batches else {}

    async def commit(self, offsets=None):
        if self.fail_commit:
            raise RuntimeError("commit rejected")
        self.commits.append(dict(offsets or {}))


def _record(value: bytes, offset: int, topic: str = "product.events", partition: int = 0):
    return SimpleNamespace(
        topic=topic, partition=partition, offset=offset, value=value
    )


def test_kafka_consumer_commits_only_after_success_and_halts_without_gap():
    async def scenario():
        events = [_event(entity_id=f"P{i}") for i in range(3)]
        records = [_record(encode_event_envelope(ev), i) for i, ev in enumerate(events)]
        tp = ("product.events", 0)
        fake = _FakeConsumer([{tp: records}])
        consumer = KafkaEventConsumer(
            fake, topics=("product.events",), group_id="cm-unit"
        )
        seen: list[dict] = []

        async def handler(event):
            seen.append(event)

        await consumer.start()
        result = await consumer.consume_available(handler, max_messages=10, timeout_ms=5)
        assert (result.fetched, result.handled, result.committed, result.failed) == (
            3,
            3,
            3,
            0,
        )
        assert result.halted is False and result.last_error_type is None
        assert [ev["event_id"] for ev in seen] == [str(ev.event_id) for ev in events]
        assert fake.commits == [{tp: 1}, {tp: 2}, {tp: 3}]
        await consumer.stop()
        assert fake.stopped

        # A handler failure commits the preceding message only, then halts.
        events2 = [_event(entity_id=f"Q{i}") for i in range(3)]
        records2 = [_record(encode_event_envelope(ev), i) for i, ev in enumerate(events2)]
        fake2 = _FakeConsumer([{tp: records2}])
        consumer2 = KafkaEventConsumer(
            fake2, topics=("product.events",), group_id="cm-unit-2"
        )
        handled_ids: list[str] = []
        observed_offsets: list[int] = []

        def failing_handler(event):
            observed_offsets.append(len(handled_ids))
            if event["event_id"] == str(events2[1].event_id):
                raise ValueError("handler failed with secret payload must not leak")
            handled_ids.append(event["event_id"])  # sync handler is supported

        result2 = await consumer2.consume_available(failing_handler, max_messages=10)
        assert (result2.fetched, result2.handled, result2.committed, result2.failed) == (
            2,
            1,
            1,
            1,
        )
        assert result2.halted is True
        assert result2.last_error_type == "ValueError"
        assert "secret" not in json.dumps(result2.as_dict())
        assert handled_ids == [str(events2[0].event_id)]
        assert fake2.commits == [{tp: 1}]
        assert consumer2.halted is True
        assert consumer2.last_error_type == "ValueError"
        with pytest.raises(KafkaConsumerHaltedError):
            await consumer2.consume_available(failing_handler)
        assert fake2.getmany_calls == 1
        await consumer2.stop()

        # Invalid wire payloads fail closed without committing.
        fake3 = _FakeConsumer([{tp: [_record(b"{not-json", 0)]}])
        consumer3 = KafkaEventConsumer(
            fake3, topics=("product.events",), group_id="cm-unit-3"
        )

        async def noop(_event):
            return None

        result3 = await consumer3.consume_available(noop)
        assert result3.failed == 1 and result3.committed == 0 and result3.halted
        assert result3.last_error_type == "EventValidationError"
        assert fake3.commits == []
        await consumer3.stop()

        # Commit failures also halt without advancing committed offsets.
        fake4 = _FakeConsumer([{tp: [_record(encode_event_envelope(events[0]), 0)]}], fail_commit=True)
        consumer4 = KafkaEventConsumer(
            fake4, topics=("product.events",), group_id="cm-unit-4"
        )
        result4 = await consumer4.consume_available(noop)
        assert (result4.handled, result4.committed, result4.failed, result4.halted) == (
            1,
            0,
            1,
            True,
        )
        assert result4.last_error_type == "RuntimeError"
        await consumer4.stop()

    _run(scenario())


def test_kafka_consumer_validation_and_settings_contract():
    async def scenario():
        fake = _FakeConsumer([])
        with pytest.raises(ValueError):
            KafkaEventConsumer(fake, topics=(), group_id="g")
        with pytest.raises(ValueError):
            KafkaEventConsumer(fake, topics=("bad topic",), group_id="g")
        with pytest.raises(ValueError):
            KafkaEventConsumer(
                fake, topics=("product.events", "product.events"), group_id="g"
            )
        with pytest.raises(ValueError):
            KafkaEventConsumer(fake, topics=("product.events",), group_id="")
        with pytest.raises(ValueError):
            KafkaEventConsumer(
                fake,
                topics=("product.events",),
                group_id="g",
                max_messages=0,
            )
        with pytest.raises(ValueError):
            KafkaEventConsumer(
                fake,
                topics=("product.events",),
                group_id="g",
                poll_timeout_ms=-1,
            )
        consumer = KafkaEventConsumer(fake, topics=("product.events",), group_id="g")
        with pytest.raises(TypeError):
            await consumer.consume_available("not-callable")
        with pytest.raises(ValueError):
            await consumer.consume_available(lambda _e: None, max_messages=0)
        with pytest.raises(ValueError):
            await consumer.consume_available(lambda _e: None, timeout_ms=-1)

    _run(scenario())

    settings = Settings()
    assert settings.outbox_db_user == "cm_outbox_publisher"
    assert settings.outbox_db == "commercemind"
    assert settings.kafka_bootstrap_list() == ["kafka:9092"]
    assert settings.kafka_consumer_auto_offset_reset == "earliest"
    with pytest.raises(ValueError):
        Settings().outbox_sqlalchemy_url()
    configured = Settings(
        outbox_db_host="127.0.0.1",
        outbox_db_port=15432,
        outbox_db="cm_test",
        outbox_db_user="cm_outbox_publisher",
        outbox_db_password=SecretStr("unit-only-secret"),
        kafka_bootstrap_servers="127.0.0.1:19092, 127.0.0.1:29092",
    )
    url = configured.outbox_sqlalchemy_url()
    assert url.drivername == "postgresql+asyncpg"
    assert url.username == "cm_outbox_publisher"
    assert url.host == "127.0.0.1" and url.port == 15432
    assert url.database == "cm_test"
    assert configured.kafka_bootstrap_list() == [
        "127.0.0.1:19092",
        "127.0.0.1:29092",
    ]
    for kwargs in (
        {"outbox_db_user": "cm_app"},
        {"outbox_db_user": "cm_migrator"},
        {"kafka_bootstrap_servers": " , "},
        {"kafka_consumer_auto_offset_reset": "middle"},
        {"outbox_batch_size": 0},
        {"outbox_lease_seconds": 0},
        {"kafka_send_timeout_sec": 0},
        {"kafka_request_timeout_ms": 50},
    ):
        with pytest.raises(ValidationError):
            Settings(**kwargs)

    with pytest.raises(ValueError):
        OutboxPublisher(None, object(), batch_size=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        OutboxPublisher(None, object(), lease_seconds=0)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        OutboxPublisher(None, object(), owner_id="")  # type: ignore[arg-type]
    publisher = OutboxPublisher(None, object())  # type: ignore[arg-type]
    assert publisher.owner_id.startswith("outbox-")
