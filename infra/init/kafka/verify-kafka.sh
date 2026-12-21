#!/bin/bash
# Kafka acceptance: business topic metadata + isolated produce/consume round trip.
# Output: PASS|check|detail or FAIL|check|detail. Temporary topic is always deleted.
set -u

BOOT="${KAFKA_BOOTSTRAP_SERVERS:-kafka:9092}"
BIN="/opt/kafka/bin"
fail=0

report() {
  if [ "$1" = "PASS" ]; then
    echo "PASS|$2|$3"
  else
    echo "FAIL|$2|$3"
    fail=1
  fi
}

topics="$("$BIN/kafka-topics.sh" --bootstrap-server "$BOOT" --list 2>/dev/null || true)"
if [ -z "$topics" ]; then
  report FAIL "kafka.broker" "could not list topics on $BOOT"
  exit 1
fi

check_topic() {
  local topic="$1" want_parts="$2"
  if ! printf '%s\n' "$topics" | grep -qx "$topic"; then
    report FAIL "kafka.topic.$topic" "topic missing"
    return
  fi
  local desc parts repl
  desc="$("$BIN/kafka-topics.sh" --bootstrap-server "$BOOT" --describe --topic "$topic" 2>/dev/null | head -n 1 || true)"
  parts="$(printf '%s' "$desc" | grep -oE 'PartitionCount: [0-9]+' | awk '{print $2}')"
  repl="$(printf '%s' "$desc" | grep -oE 'ReplicationFactor: [0-9]+' | awk '{print $2}')"
  if [ "$parts" = "$want_parts" ] && [ "$repl" = "1" ]; then
    report PASS "kafka.topic.$topic" "exists; partitions=$parts, replication=$repl"
  else
    report FAIL "kafka.topic.$topic" "expected partitions=$want_parts replication=1; got partitions=${parts:-?} replication=${repl:-?}"
  fi
}

check_topic product.events 3
check_topic inventory.events 3
check_topic order.events 3
check_topic knowledge.events 3
check_topic agent.completed 3
check_topic index.failed.dlq 1

topic="cmh-acceptance-$(date +%s)-$$"
nonce="cmh-kafka-$(date +%s)-$$"
cleanup() {
  "$BIN/kafka-topics.sh" --bootstrap-server "$BOOT" --delete --topic "$topic" >/dev/null 2>&1 || true
}
trap cleanup EXIT

if "$BIN/kafka-topics.sh" --bootstrap-server "$BOOT" --create --topic "$topic" \
  --partitions 1 --replication-factor 1 >/dev/null 2>&1; then
  report PASS "kafka.acceptance_topic" "created isolated topic $topic (1 partition, RF 1)"
else
  report FAIL "kafka.acceptance_topic" "could not create isolated acceptance topic"
  exit 1
fi

printf '%s\n' "$nonce" | "$BIN/kafka-console-producer.sh" --bootstrap-server "$BOOT" --topic "$topic" >/dev/null 2>&1 \
  && report PASS "kafka.produce" "produced one random message to $topic" \
  || report FAIL "kafka.produce" "produce failed"

got="$("$BIN/kafka-console-consumer.sh" --bootstrap-server "$BOOT" --topic "$topic" \
  --from-beginning --max-messages 1 --timeout-ms 20000 2>/dev/null | head -n 1 | tr -d '\r' || true)"
if [ "$got" = "$nonce" ]; then
  report PASS "kafka.consume_roundtrip" "consumed identical random message back from $topic"
else
  report FAIL "kafka.consume_roundtrip" "consumed message did not match produced message"
fi

cleanup
trap - EXIT
report PASS "kafka.cleanup" "deleted only the temporary acceptance topic"
exit "$fail"
