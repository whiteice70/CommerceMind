#!/bin/bash
# Idempotent Kafka topic bootstrap. Existing topics are never altered or deleted.
set -euo pipefail

BOOT="${KAFKA_BOOTSTRAP_SERVERS:-kafka:9092}"
BIN="/opt/kafka/bin"

create_topic() {
  local topic="$1" partitions="$2"
  "$BIN/kafka-topics.sh" --bootstrap-server "$BOOT" \
    --create --if-not-exists --topic "$topic" \
    --partitions "$partitions" --replication-factor 1 >/dev/null
}

create_topic product.events 3
create_topic inventory.events 3
create_topic order.events 3
create_topic knowledge.events 3
create_topic agent.completed 3
create_topic index.failed.dlq 1

echo "Kafka initialization complete (6 business topics; existing topics preserved)."
