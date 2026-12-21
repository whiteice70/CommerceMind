#!/usr/bin/env bash
# Grouped startup for CommerceMind infrastructure: core -> worker -> ai -> observe -> langfuse.
# One-shot init services must exit 0; long-running services with healthchecks must become healthy.
# Never deletes volumes and never uses --remove-orphans.
# Usage: scripts/start.sh [core|worker|ai|observe|langfuse|all ...]
set -uo pipefail
# shellcheck source=lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

ALL_GROUPS=(core worker ai observe langfuse)
declare -A GROUP_SERVICES GROUP_ONESHOT GROUP_TIMEOUT
GROUP_SERVICES[core]="postgres postgres-init redis-cache minio minio-init"
GROUP_ONESHOT[core]="postgres-init minio-init"
GROUP_TIMEOUT[core]=360
GROUP_SERVICES[worker]="redis-broker kafka kafka-init"
GROUP_ONESHOT[worker]="kafka-init"
GROUP_TIMEOUT[worker]=360
GROUP_SERVICES[ai]="etcd milvus elasticsearch elasticsearch-init neo4j"
GROUP_ONESHOT[ai]="elasticsearch-init"
GROUP_TIMEOUT[ai]=480
GROUP_SERVICES[observe]="otel-collector prometheus loki alloy grafana"
GROUP_ONESHOT[observe]=""
GROUP_TIMEOUT[observe]=420
GROUP_SERVICES[langfuse]="clickhouse langfuse-redis langfuse-worker langfuse-web"
GROUP_ONESHOT[langfuse]=""
GROUP_TIMEOUT[langfuse]=600

profiles_for() {
  case "$1" in
    core) echo "--profile core" ;;
    worker) echo "--profile core --profile worker" ;;
    ai) echo "--profile core --profile ai" ;;
    observe) echo "--profile core --profile observe" ;;
    langfuse) echo "--profile core --profile langfuse" ;;
    *) return 1 ;;
  esac
}

core_running() {
  local cid
  cid="$(dc ps -q postgres 2>/dev/null | head -n 1 || true)"
  [ -n "$cid" ] && [ "$(docker inspect -f '{{.State.Running}}' "$cid" 2>/dev/null || echo false)" = "true" ]
}

wait_group() {
  local group="$1" timeout="$2"
  local services="${GROUP_SERVICES[$group]}"
  local oneshot=" ${GROUP_ONESHOT[$group]} "
  local deadline=$((SECONDS + timeout))
  local pending failed all_ok cid info status health exitcode has_hc svc

  while :; do
    pending=""; failed=""; all_ok=1
    for svc in $services; do
      cid="$(dc ps -a -q "$svc" 2>/dev/null | head -n 1 || true)"
      if [ -z "$cid" ]; then
        all_ok=0; pending="$pending $svc(no-container)"; continue
      fi
      info="$(docker inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{.State.ExitCode}}|{{if .Config.Healthcheck}}yes{{else}}no{{end}}' "$cid" 2>/dev/null || echo 'missing|none|1|no')"
      IFS='|' read -r status health exitcode has_hc <<< "$info"
      case "$oneshot" in
        *" $svc "*)
          case "$status" in
            exited)
              if [ "$exitcode" != "0" ]; then
                all_ok=0; failed="$failed $svc(exit=$exitcode)"
              fi
              ;;
            created|running|restarting)
              all_ok=0; pending="$pending $svc($status)"
              ;;
            *)
              all_ok=0; failed="$failed $svc($status)"
              ;;
          esac
          ;;
        *)
          if [ "$status" = "running" ]; then
            if [ "$has_hc" = "yes" ] && [ "$health" != "healthy" ]; then
              all_ok=0; pending="$pending $svc(health=$health)"
            fi
          elif [ "$status" = "created" ] || [ "$status" = "restarting" ]; then
            all_ok=0; pending="$pending $svc($status)"
          else
            all_ok=0; failed="$failed $svc($status)"
          fi
          ;;
      esac
    done

    if [ "$all_ok" -eq 1 ]; then
      echo "[ OK ] group=$group all services ready"
      return 0
    fi
    if [ -n "$failed" ]; then
      echo "ERROR: group=$group failed:$failed" >&2
      echo "Inspect one service log: ENV_FILE=$ENV_FILE_COMPOSE docker compose --env-file \"$ENV_FILE_COMPOSE\" -p $PROJECT -f \"$PROJECT_DIR/compose.yaml\" logs --tail 80 <service>" >&2
      return 1
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "ERROR: group=$group timed out after ${timeout}s; still waiting:$pending" >&2
      return 1
    fi
    sleep 2
  done
}

snapshot_resources() {
  local group="$1" ts f ids
  ts="$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$INFRA_DIR/reports"
  f="$INFRA_DIR/reports/resources-${PROJECT}-${group}-${ts}.txt"
  {
    echo "project=$PROJECT group=$group snapshot=$(now_iso)"
    echo "-- compose ps --"
    dc ps -a --format 'table {{.Name}}\t{{.Service}}\t{{.Status}}' 2>&1 || true
    echo
    echo "-- docker stats (this project) --"
    ids="$(dc ps -q 2>/dev/null || true)"
    if [ -n "$ids" ]; then
      # shellcheck disable=SC2086
      docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}' $ids 2>&1 || true
    else
      echo "no running containers"
    fi
  } > "$f"
  echo "[SNAPSHOT] $PROJECT_DIR/reports/$(basename "$f")"
}

check_headroom() {
  local ids out rc free used total
  ids="$(docker ps -q 2>/dev/null || true)"
  [ -z "$ids" ] && return 0
  # shellcheck disable=SC2086
  out="$(docker stats --no-stream --format '{{.MemUsage}}' $ids 2>/dev/null | "$PYTHON" -c '
import re, subprocess, sys
def to_bytes(s):
    m = re.match(r"([0-9.]+)\s*([KMGTP]?i?B)", s.strip())
    if not m:
        return 0.0
    mult = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
            "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
    return float(m.group(1)) * mult.get(m.group(2), 1)
used = sum(to_bytes(line.split("/")[0]) for line in sys.stdin if line.strip())
t = subprocess.run(["docker", "info", "--format", "{{.MemTotal}}"], capture_output=True, text=True)
try:
    total = float((t.stdout or "0").strip())
except ValueError:
    total = 0.0
free = (total - used) / 1024**3
print(f"{free:.2f} {used/1024**3:.2f} {total/1024**3:.2f}")
sys.exit(0 if free >= 2.0 else 2)
')"
  rc=$?
  read -r free used total <<< "$out" || true
  if [ "$rc" -eq 0 ]; then
    echo "[MEM] estimated engine headroom free=${free}GiB used=${used}GiB total=${total}GiB"
  else
    echo "[MEM] WARNING estimated free=${free:-?}GiB is below 2GiB threshold (used=${used:-?}GiB total=${total:-?}GiB)" >&2
  fi
  return "$rc"
}

preflight_images() {
  local img missing=0
  while IFS= read -r img; do
    [ -z "$img" ] && continue
    if ! docker image inspect "$img" >/dev/null 2>&1; then
      echo "MISSING IMAGE: $img" >&2
      missing=1
    fi
  done < <(dc --profile "*" config --images 2>/dev/null | sort -u)
  return "$missing"
}

start_one() {
  local group="$1"
  local -a pflags
  read -r -a pflags <<< "$(profiles_for "$group")"
  echo
  echo "=== Starting group: $group ==="
  echo "[UP] docker compose ${pflags[*]} up -d"
  if ! dc "${pflags[@]}" up -d; then
    echo "ERROR: compose up failed for group $group" >&2
    return 1
  fi
  wait_group "$group" "${GROUP_TIMEOUT[$group]}"
}

main() {
  local -a groups=()
  local arg g
  if [ "$#" -eq 0 ]; then
    groups=("${ALL_GROUPS[@]}")
  else
    for arg in "$@"; do
      case "$arg" in
        all) groups+=("${ALL_GROUPS[@]}") ;;
        core|worker|ai|observe|langfuse) groups+=("$arg") ;;
        *) echo "ERROR: unknown group '$arg' (use core|worker|ai|observe|langfuse|all)" >&2; return 2 ;;
      esac
    done
  fi

  echo "=== CommerceMind grouped startup ($(now_iso)) project=$PROJECT env=$ENV_FILE_COMPOSE ==="
  "$PYTHON" "$SCRIPT_DIR/gen-env.py" --check --env-file "$ENV_FILE" || return 1
  if ! dc --profile "*" config --quiet; then
    echo "ERROR: compose config validation failed" >&2
    return 1
  fi
  if ! preflight_images; then
    echo "ERROR: required images are missing. Run scripts/pull-images.sh first (or .\\scripts\\cm.ps1 pull)." >&2
    return 1
  fi

  local i total="${#groups[@]}" group
  for ((i = 0; i < total; i++)); do
    group="${groups[$i]}"
    if [ "$group" != "core" ] && ! core_running; then
      echo "[INFO] core is not running yet; starting core before $group"
      start_one core || return 1
      snapshot_resources core
    fi
    start_one "$group" || {
      echo "Startup stopped at group $group. Existing data volumes were not modified or removed." >&2
      return 1
    }
    snapshot_resources "$group"

    check_headroom
    local hrc=$?
    if [ "$hrc" -eq 2 ]; then
      if [ $((i + 1)) -lt "$total" ]; then
        echo "[PAUSE] Not adding more groups while estimated free memory is below 2 GiB." >&2
        echo "        Previously started services remain running. Free memory or stop non-core groups, then run: scripts/start.sh <next-group>" >&2
        return 3
      fi
      echo "[WARN] Final group started, but estimated headroom is below 2 GiB. Monitor resources before adding load." >&2
    fi
  done

  echo
  echo "Startup complete for: ${groups[*]}"
  echo "Next: scripts/verify.sh"
}

main "$@"
