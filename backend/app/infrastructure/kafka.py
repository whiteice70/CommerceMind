"""Kafka producer/consumer adapters for business events.

The producer wraps ``AIOKafkaProducer`` with bounded send timeouts. The
consumer disables auto-commit and commits each message offset only after the
handler returns successfully; on a handler, decode or commit failure it halts
without committing so a restarted consumer resumes from the last committed
offset with no event gap. Inbox/jobs persistence and deduplication are added by
M2-03 on top of this adapter.
"""
from __future__ import annotations

import asyncio
import inspect
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from app.infrastructure.outbox import parse_event_envelope

_TOPIC_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,248}$")

# One consumer group per business domain/topic (design section 5.3).
DEFAULT_GROUP_BY_TOPIC: dict[str, str] = {
    "product.events": "cm.product-index",
    "inventory.events": "cm.inventory-index",
    "knowledge.events": "cm.knowledge-index",
    "order.events": "cm.order-events",
    "agent.completed": "cm.agent-completed",
}


class KafkaConsumerHaltedError(RuntimeError):
    """The consumer stopped on an uncommitted failure; restart it to resume."""


@dataclass(frozen=True)
class ConsumerBatchResult:
    fetched: int
    handled: int
    committed: int
    failed: int
    last_error_type: str | None
    halted: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "fetched": self.fetched,
            "handled": self.handled,
            "committed": self.committed,
            "failed": self.failed,
            "last_error_type": self.last_error_type,
            "halted": self.halted,
        }


def default_consumer_group(topic: str) -> str:
    valid_topic(topic)
    try:
        return DEFAULT_GROUP_BY_TOPIC[topic]
    except KeyError:
        raise ValueError(f"no default consumer group for topic: {topic}") from None


def valid_topic(topic: str) -> str:
    if not isinstance(topic, str) or not _TOPIC_PATTERN.fullmatch(topic):
        raise ValueError("kafka topic name is invalid")
    return topic


def create_kafka_producer(settings: Any) -> AIOKafkaProducer:
    """Build a producer without connecting; callers start() before sending."""
    brokers = settings.kafka_bootstrap_list()
    if not brokers:
        raise ValueError("KAFKA_BOOTSTRAP_SERVERS must contain at least one broker")
    return AIOKafkaProducer(
        bootstrap_servers=brokers,
        client_id=settings.kafka_client_id,
        acks="all",
        request_timeout_ms=settings.kafka_request_timeout_ms,
        metadata_max_age_ms=settings.kafka_metadata_max_age_ms,
        retry_backoff_ms=100,
        linger_ms=0,
    )


class KafkaProducerAdapter:
    """Thin adapter exposing the outbox publisher's send contract."""

    def __init__(self, producer: Any, *, send_timeout: float = 5.0) -> None:
        if send_timeout <= 0:
            raise ValueError("send_timeout must be > 0")
        self._producer = producer
        self._send_timeout = send_timeout
        self._started = False

    @classmethod
    def from_settings(cls, settings: Any) -> "KafkaProducerAdapter":
        return cls(
            create_kafka_producer(settings),
            send_timeout=settings.kafka_send_timeout_sec,
        )

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        await self._producer.start()
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        try:
            await self._producer.stop()
        finally:
            self._started = False

    async def send_and_wait(self, topic: str, key: bytes, value: bytes) -> Any:
        if not self._started:
            raise RuntimeError("kafka producer is not started")
        valid_topic(topic)
        return await asyncio.wait_for(
            self._producer.send_and_wait(topic, key=key, value=value),
            timeout=self._send_timeout,
        )


class KafkaEventConsumer:
    """Manual-commit Kafka consumer for validated event envelopes."""

    def __init__(
        self,
        consumer: Any,
        *,
        topics: Sequence[str],
        group_id: str,
        poll_timeout_ms: int = 500,
        max_messages: int = 100,
    ) -> None:
        topic_tuple = tuple(topics)
        if not topic_tuple:
            raise ValueError("at least one topic is required")
        for topic in topic_tuple:
            valid_topic(topic)
        if len(set(topic_tuple)) != len(topic_tuple):
            raise ValueError("topics must not contain duplicates")
        if not isinstance(group_id, str) or not 1 <= len(group_id) <= 249:
            raise ValueError("group_id is invalid")
        if isinstance(poll_timeout_ms, bool) or not isinstance(poll_timeout_ms, int) or poll_timeout_ms < 0:
            raise ValueError("poll_timeout_ms must be a non-negative integer")
        if isinstance(max_messages, bool) or not isinstance(max_messages, int) or not 1 <= max_messages <= 1_000:
            raise ValueError("max_messages must be an integer in [1, 1000]")
        self._consumer = consumer
        self.topics = topic_tuple
        self.group_id = group_id
        self._poll_timeout_ms = poll_timeout_ms
        self._max_messages = max_messages
        self._halted = False
        self._last_error_type: str | None = None

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        *,
        topics: Sequence[str],
        group_id: str,
        auto_offset_reset: str | None = None,
    ) -> "KafkaEventConsumer":
        topic_tuple = tuple(topics)
        if not topic_tuple:
            raise ValueError("at least one topic is required")
        for topic in topic_tuple:
            valid_topic(topic)
        if len(set(topic_tuple)) != len(topic_tuple):
            raise ValueError("topics must not contain duplicates")
        if not isinstance(group_id, str) or not 1 <= len(group_id) <= 249:
            raise ValueError("group_id is invalid")
        reset = auto_offset_reset or settings.kafka_consumer_auto_offset_reset
        if reset not in {"earliest", "latest"}:
            raise ValueError("auto_offset_reset must be earliest or latest")
        brokers = settings.kafka_bootstrap_list()
        if not brokers:
            raise ValueError("KAFKA_BOOTSTRAP_SERVERS must contain at least one broker")
        consumer = AIOKafkaConsumer(
            *topic_tuple,
            bootstrap_servers=brokers,
            group_id=group_id,
            client_id=settings.kafka_client_id,
            enable_auto_commit=False,
            auto_offset_reset=reset,
            request_timeout_ms=settings.kafka_request_timeout_ms,
            metadata_max_age_ms=settings.kafka_metadata_max_age_ms,
        )
        return cls(
            consumer,
            topics=topic_tuple,
            group_id=group_id,
            poll_timeout_ms=settings.kafka_consumer_poll_timeout_ms,
            max_messages=settings.kafka_consumer_max_messages,
        )

    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def last_error_type(self) -> str | None:
        return self._last_error_type

    async def start(self) -> None:
        await self._consumer.start()

    async def stop(self) -> None:
        await self._consumer.stop()

    async def consume_available(
        self,
        handler: Callable[[dict[str, Any]], Awaitable[None] | None],
        *,
        max_messages: int | None = None,
        timeout_ms: int | None = None,
    ) -> ConsumerBatchResult:
        """Fetch and handle one batch; commit each offset only after success.

        On decode/handler/commit failure the consumer halts without committing
        the failed record. The caller must stop it and start a new consumer in
        the same group to resume at the failed offset (no gap; at-least-once).
        """
        if self._halted:
            raise KafkaConsumerHaltedError(
                f"consumer halted after {self._last_error_type or 'an error'}; restart to resume"
            )
        if not callable(handler):
            raise TypeError("handler must be callable")
        limit = self._max_messages if max_messages is None else max_messages
        timeout = self._poll_timeout_ms if timeout_ms is None else timeout_ms
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1_000:
            raise ValueError("max_messages must be an integer in [1, 1000]")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0:
            raise ValueError("timeout_ms must be a non-negative integer")

        batches = await self._consumer.getmany(timeout_ms=timeout, max_records=limit)
        fetched = 0
        handled = 0
        committed = 0
        for topic_partition, records in batches.items():
            for record in records:
                fetched += 1
                try:
                    event = parse_event_envelope(record.value)
                    outcome = handler(event)
                    if inspect.isawaitable(outcome):
                        await outcome
                except Exception as exc:  # noqa: BLE001 - never commit failed work
                    self._halted = True
                    self._last_error_type = type(exc).__name__
                    return ConsumerBatchResult(
                        fetched=fetched,
                        handled=handled,
                        committed=committed,
                        failed=1,
                        last_error_type=self._last_error_type,
                        halted=True,
                    )
                handled += 1
                try:
                    await self._consumer.commit(
                        {topic_partition: record.offset + 1}
                    )
                except Exception as exc:  # noqa: BLE001 - ambiguous commit stops
                    self._halted = True
                    self._last_error_type = type(exc).__name__
                    return ConsumerBatchResult(
                        fetched=fetched,
                        handled=handled,
                        committed=committed,
                        failed=1,
                        last_error_type=self._last_error_type,
                        halted=True,
                    )
                committed += 1
        return ConsumerBatchResult(
            fetched=fetched,
            handled=handled,
            committed=committed,
            failed=0,
            last_error_type=None,
            halted=self._halted,
        )
