#!/usr/bin/env bash
# Stop selected groups WITHOUT removing containers or volumes (never `down -v`).
# Usage: scripts/stop.sh [all] | scripts/stop.sh langfuse observe ...
set -uo pipefail
# shellcheck source=lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

declare -A GROUP_SERVICES
GROUP_SERVICES[core]="postgres postgres-init redis-cache minio minio-init"
GROUP_SERVICES[worker]="redis-broker kafka kafka-init"
GROUP_SERVICES[ai]="etcd milvus elasticsearch elasticsearch-init neo4j"
GROUP_SERVICES[observe]="otel-collector prometheus loki alloy grafana"
GROUP_SERVICES[langfuse]="clickhouse langfuse-redis langfuse-worker langfuse-web"

stop_group() {
  local group="$1"
  if [ -z "${GROUP_SERVICES[$group]:-}" ]; then
    echo "ERROR: unknown group '$group'" >&2
    return 2
  fi
  echo "Stopping group $group (containers and volumes are kept): ${GROUP_SERVICES[$group]}"
  # shellcheck disable=SC2086
  dc --profile "*" stop ${GROUP_SERVICES[$group]} >/dev/null
}

if [ "$#" -eq 0 ] || [ "$1" = "all" ]; then
  for g in langfuse observe ai worker core; do
    stop_group "$g" || exit 1
  done
else
  for g in "$@"; do
    stop_group "$g" || exit 1
  done
fi

echo "Stopped. Data volumes were not removed. Restart with: scripts/start.sh <group|all>"
