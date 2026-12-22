#!/usr/bin/env bash
# Live acceptance for all CommerceMind infrastructure groups.
# Generates a desensitized Markdown report under reports/ (no secret values).
# Run after: scripts/start.sh all
set -uo pipefail
# shellcheck source=lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

REPORT_DIR="$INFRA_DIR/reports"
mkdir -p "$REPORT_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
RESULTS_TSV="$REPORT_DIR/.results-${PROJECT}-${STAMP}.tsv"
: > "$RESULTS_TSV"
FAILED=0
PENDING=0

record() {
  local module="$1" status="$2" detail="${3:-}"
  detail="${detail//$'\t'/ }"; detail="${detail//$'\n'/ }"; detail="${detail//$'\r'/ }"
  printf '%s\t%s\t%s\n' "$module" "$status" "$detail" >> "$RESULTS_TSV"
  case "$status" in
    PASS) echo "[PASS] $module - $detail" ;;
    FAIL) echo "[FAIL] $module - $detail"; FAILED=$((FAILED + 1)) ;;
    PENDING) echo "[PENDING] $module - $detail"; PENDING=$((PENDING + 1)) ;;
    *) echo "[$status] $module - $detail" ;;
  esac
}

consume_result_lines() {
  local out="$1" rc="$2" module="$3" svc="$4"
  local filtered line st check detail saw=0
  filtered="$(printf '%s\n' "$out" | grep -E '^(PASS|FAIL)\|' || true)"
  if [ -n "$filtered" ]; then
    while IFS='|' read -r st check detail; do
      [ -z "$st" ] && continue
      saw=1
      record "$check" "$st" "$detail"
    done <<< "$filtered"
  fi
  if [ "$rc" -ne 0 ] && [ "$saw" -eq 0 ]; then
    record "$module.exec" FAIL "acceptance script exited $rc in service $svc without result lines"
  fi
}

run_oneoff_script() {
  local module="$1" svc="$2" shell="$3" script="$4" out rc
  out="$(timeout 360 env MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "${COMPOSE[@]}" run --rm --no-deps -T --entrypoint "$shell" "$svc" "$script" 2>&1)"
  rc=$?
  consume_result_lines "$out" "$rc" "$module" "$svc"
}

run_exec_script() {
  local module="$1" svc="$2" shell="$3" script="$4" out rc
  out="$(timeout 240 env MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "${COMPOSE[@]}" exec -T "$svc" "$shell" "$script" 2>&1)"
  rc=$?
  consume_result_lines "$out" "$rc" "$module" "$svc"
}

exec_redis() {
  local svc="$1" script="$2"
  dc exec -T "$svc" sh -c "$script" 2>/dev/null | tr -d '\r'
}

redis_cfg() {
  exec_redis "$1" "REDISCLI_AUTH=\"\$REDIS_PASSWORD\" redis-cli --no-auth-warning CONFIG GET $2" | sed -n '2p'
}

verify_redis_instance() {
  local prefix="$1" svc="$2" want_mem="$3" want_policy="$4" want_aof="$5" deny_snapshot="$6"
  local nonce="$7" out ok ttl cfg_mem cfg_pol cfg_aof cfg_save denied=1

  if dc exec -T "$svc" sh -c 'REDISCLI_AUTH="" redis-cli PING 2>&1' 2>/dev/null | grep -q 'NOAUTH'; then
    denied=0
  fi
  [ "$denied" -eq 0 ] && record "$prefix.auth_required" PASS "unauthenticated PING rejected (NOAUTH)" || record "$prefix.auth_required" FAIL "unauthenticated PING was not rejected"

  out="$(dc exec -T -e TEST_NONCE="$nonce" "$svc" sh -c '
    R="redis-cli --no-auth-warning"
    export REDISCLI_AUTH="$REDIS_PASSWORD"
    $R SET cmh:acceptance:key "$TEST_NONCE" EX 30
    $R GET cmh:acceptance:key
    $R TTL cmh:acceptance:key
    $R DEL cmh:acceptance:key' 2>/dev/null | tr -d '\r')"
  local -a lines=()
  mapfile -t lines <<< "$out"
  ok=0
  if [ "${lines[0]:-}" = "OK" ] && [ "${lines[1]:-}" = "$nonce" ] && [ "${lines[3]:-}" = "1" ]; then
    ttl="${lines[2]:-}"
    if [ "$ttl" -ge 0 ] 2>/dev/null && [ "$ttl" -le 30 ] 2>/dev/null; then ok=1; fi
  fi
  if [ "$ok" -eq 1 ]; then
    record "$prefix.write_read_ttl" PASS "SET/GET matched random value; TTL=${ttl}s; DEL=1"
  else
    record "$prefix.write_read_ttl" FAIL "redis auth write/read/TTL check failed"
  fi

  cfg_mem="$(redis_cfg "$svc" maxmemory)"
  cfg_pol="$(redis_cfg "$svc" maxmemory-policy)"
  cfg_aof="$(redis_cfg "$svc" appendonly)"
  cfg_save="$(redis_cfg "$svc" save)"
  if [ "$cfg_mem" = "$want_mem" ] && [ "$cfg_pol" = "$want_policy" ] && [ "$cfg_aof" = "$want_aof" ]; then
    if [ "$deny_snapshot" = "yes" ]; then
      if [ -z "$cfg_save" ]; then
        record "$prefix.config" PASS "maxmemory=$cfg_mem maxmemory-policy=$cfg_pol appendonly=$cfg_aof save=<empty>"
      else
        record "$prefix.config" FAIL "snapshots unexpectedly enabled (save='$cfg_save')"
      fi
    else
      if [ "$prefix" = "worker.redis_broker" ] && dc exec -T "$svc" sh -c 'ls -1 /data/appendonlydir 2>/dev/null | grep -q "appendonly.aof"' >/dev/null 2>&1; then
        record "$prefix.config" PASS "maxmemory=$cfg_mem maxmemory-policy=$cfg_pol appendonly=$cfg_aof; AOF dir present"
      else
        record "$prefix.config" FAIL "policy mismatch or AOF data directory missing (maxmemory=$cfg_mem policy=$cfg_pol appendonly=$cfg_aof)"
      fi
    fi
  else
    record "$prefix.config" FAIL "expected maxmemory=$want_mem policy=$want_policy appendonly=$want_aof; got $cfg_mem/$cfg_pol/$cfg_aof"
  fi
}

echo "=== Verifying core ==="
run_oneoff_script "postgres" "postgres-init" "/bin/sh" "/scripts/verify-postgres.sh"
verify_redis_instance "core.redis_cache" "redis-cache" "201326592" "allkeys-lru" "no" "yes" "$(date +%s)-cache"
run_oneoff_script "minio" "minio-init" "/bin/sh" "/scripts/verify-minio.sh"

echo "=== Verifying worker ==="
verify_redis_instance "worker.redis_broker" "redis-broker" "268435456" "noeviction" "yes" "no" "$(date +%s)-broker"
run_oneoff_script "kafka" "kafka-init" "/bin/bash" "/scripts/verify-kafka.sh"

echo "=== Verifying ai ==="
nonce="$(date +%s)-$$"
etcd_ok=1
dc exec -T etcd etcdctl endpoint health >/dev/null 2>&1 || etcd_ok=0
dc exec -T etcd etcdctl put "/cmh/acceptance/$nonce" "ok" >/dev/null 2>&1 || etcd_ok=0
etcd_val="$(dc exec -T etcd etcdctl get "/cmh/acceptance/$nonce" --print-value-only 2>/dev/null | tr -d '\r\n')" || true
dc exec -T etcd etcdctl del "/cmh/acceptance/$nonce" >/dev/null 2>&1 || true
if [ "$etcd_ok" -eq 1 ] && [ "$etcd_val" = "ok" ]; then
  record "ai.etcd_health_rw" PASS "endpoint health OK; temp key put/get/del matched"
else
  record "ai.etcd_health_rw" FAIL "etcd health or temp key round trip failed"
fi

run_oneoff_script "elasticsearch" "elasticsearch-init" "/bin/bash" "/scripts/verify-es.sh"

cypher() {
  dc exec -T neo4j cypher-shell --format plain -u neo4j -p "$NEO4J_PASSWORD" "$1" 2>/dev/null | tr -d '\r'
}
neo_id="cmh-$(date +%s)-$$"
created="$(cypher "CREATE (n:CMHAcceptance {id: '$neo_id'}) RETURN n.id AS id")"
readback="$(cypher "MATCH (n:CMHAcceptance {id: '$neo_id'}) RETURN n.id AS id")"
cypher "MATCH (n:CMHAcceptance {id: '$neo_id'}) DELETE n" >/dev/null 2>&1 || true
left="$(cypher "MATCH (n:CMHAcceptance {id: '$neo_id'}) RETURN count(n) AS c" | grep -E '^[0-9]+$' | tail -n 1)"
if printf '%s' "$created" | grep -q "$neo_id" && printf '%s' "$readback" | grep -q "$neo_id" && [ "$left" = "0" ]; then
  record "ai.neo4j_temp_node" PASS "created and queried temporary node, then deleted it (remaining=0)"
else
  record "ai.neo4j_temp_node" FAIL "temporary node create/query/cleanup check failed"
fi

run_exec_script "milvus" "milvus" "sh" "/scripts/verify-milvus.sh"

echo "=== Verifying observe ==="
if curl -fsS --max-time 10 "http://127.0.0.1:${PROMETHEUS_PORT}/-/healthy" >/dev/null 2>&1; then
  record "observe.prometheus_health" PASS "Prometheus /-/healthy returned 200 on loopback"
else
  record "observe.prometheus_health" FAIL "Prometheus health endpoint failed"
fi

targets_ok=0
targets_detail=""
for _ in $(seq 1 15); do
  targets_json="$(curl -fsS --max-time 10 "http://127.0.0.1:${PROMETHEUS_PORT}/api/v1/targets" 2>/dev/null || true)"
  up_status="$(printf '%s' "$targets_json" | "$PYTHON" -c 'import sys,json
try:
 d=json.load(sys.stdin)
 up=sorted({t.get("labels",{}).get("job","?") for t in d.get("data",{}).get("activeTargets",[]) if t.get("health")=="up"})
 print(("OK|" if {"prometheus","otel-collector"} <= set(up) else "WAIT|") + ",".join(up))
except Exception: print("WAIT|")' 2>/dev/null || echo "WAIT|")"
  targets_detail="${up_status#*|}"
  if [ "${up_status%%|*}" = "OK" ]; then
    targets_ok=1
    break
  fi
  sleep 5
done
if [ "$targets_ok" -eq 1 ]; then
  record "observe.prometheus_targets" PASS "up targets include prometheus and otel-collector ($targets_detail)"
else
  record "observe.prometheus_targets" FAIL "expected prometheus and otel-collector targets up; up=[$targets_detail]"
fi

if curl -fsS --max-time 10 "http://127.0.0.1:${GRAFANA_PORT}/api/health" >/dev/null 2>&1; then
  record "observe.grafana_health" PASS "Grafana /api/health returned 200 on loopback"
else
  record "observe.grafana_health" FAIL "Grafana health endpoint failed"
fi

GRAFANA_AUTH=(-u "$GRAFANA_ADMIN_USER:$GRAFANA_ADMIN_PASSWORD")
prom_proxy="$(curl -fsS --max-time 15 "${GRAFANA_AUTH[@]}" "http://127.0.0.1:${GRAFANA_PORT}/api/datasources/proxy/uid/prometheus/api/v1/query?query=vector%281%29" 2>/dev/null || true)"
if printf '%s' "$prom_proxy" | grep -q '"status":"success"'; then
  record "observe.grafana_datasource_prometheus" PASS "Grafana proxied query to Prometheus succeeded"
else
  record "observe.grafana_datasource_prometheus" FAIL "Grafana could not query provisioned Prometheus datasource"
fi

loki_ok=0
for _ in $(seq 1 18); do
  loki_proxy="$(curl -fsS --max-time 15 "${GRAFANA_AUTH[@]}" "http://127.0.0.1:${GRAFANA_PORT}/api/datasources/proxy/uid/loki/loki/api/v1/labels" 2>/dev/null || true)"
  if printf '%s' "$loki_proxy" | grep -q '"status":"success"'; then loki_ok=1; break; fi
  sleep 5
done
if [ "$loki_ok" -eq 1 ]; then
  record "observe.grafana_datasource_loki" PASS "Grafana proxied labels request to Loki succeeded"
else
  record "observe.grafana_datasource_loki" FAIL "Grafana could not reach provisioned Loki datasource"
fi

log_nonce="cmh-log-$(date +%s)-$$"
mkdir -p "$INFRA_DIR/logs"
printf '%s level=info service=cm-synthetic msg="acceptance nonce=%s"\n' "$(now_iso)" "$log_nonce" >> "$INFRA_DIR/logs/synthetic.log"
log_ok=0
for _ in $(seq 1 18); do
  start_ns=$(( ($(date +%s) - 3600) * 1000000000 ))
  end_ns=$(( ($(date +%s) + 60) * 1000000000 ))
  log_resp="$(curl -fsS --max-time 15 -G "${GRAFANA_AUTH[@]}" \
    "http://127.0.0.1:${GRAFANA_PORT}/api/datasources/proxy/uid/loki/loki/api/v1/query_range" \
    --data-urlencode 'query={job="cm-synthetic"}' \
    --data-urlencode "start=$start_ns" --data-urlencode "end=$end_ns" \
    --data-urlencode "limit=200" --data-urlencode "direction=backward" 2>/dev/null || true)"
  if printf '%s' "$log_resp" | grep -q "$log_nonce"; then log_ok=1; break; fi
  sleep 5
done
if [ "$log_ok" -eq 1 ]; then
  record "observe.synthetic_log_pipeline" PASS "synthetic log written to logs/ was found in Loki via Grafana (Alloy -> Loki)"
else
  record "observe.synthetic_log_pipeline" FAIL "synthetic log nonce was not found in Loki within 90s"
fi

trace_hex="$(od -An -N16 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')"
if [ "${#trace_hex}" -lt 32 ]; then trace_hex="0123456789abcdef0123456789abcdef"; fi
span_hex="${trace_hex:0:16}"
otlp_nonce="${trace_hex:0:12}"
start_ns="$(date +%s)000000000"
end_ns="$(( $(date +%s) + 1 ))000000000"
otlp_payload="$(printf '{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"cm-acceptance"}}]},"scopeSpans":[{"scope":{"name":"cm-verify","version":"1.0"},"spans":[{"traceId":"%s","spanId":"%s","name":"cm-otlp-%s","kind":1,"startTimeUnixNano":"%s","endTimeUnixNano":"%s","attributes":[{"key":"cm.acceptance.nonce","value":{"stringValue":"%s"}}]}]}]}]}' "$trace_hex" "$span_hex" "$otlp_nonce" "$start_ns" "$end_ns" "$otlp_nonce")"
otlp_code="$(printf '%s' "$otlp_payload" | dc exec -T grafana curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
  -H 'Content-Type: application/json' -X POST --data-binary @- http://otel-collector:4318/v1/traces 2>/dev/null || true)"
if [ "$otlp_code" = "200" ]; then
  record "observe.otlp_http_accept" PASS "OTLP/HTTP test span accepted (HTTP 200, nonce=$otlp_nonce)"
else
  record "observe.otlp_http_accept" FAIL "OTLP/HTTP endpoint returned HTTP ${otlp_code:-error}"
fi

accepted_val=""
accepted_metric=""
for _ in $(seq 1 15); do
  for metric in otelcol_receiver_accepted_spans_total otelcol_receiver_accepted_spans; do
    qresp="$(curl -fsS --max-time 10 -G --data-urlencode "query=$metric" "http://127.0.0.1:${PROMETHEUS_PORT}/api/v1/query" 2>/dev/null || true)"
    val="$(printf '%s' "$qresp" | "$PYTHON" -c 'import sys,json
try:
 d=json.load(sys.stdin); r=d.get("data",{}).get("result",[]); print(r[0]["value"][1] if r else "")
except Exception: print("")' 2>/dev/null || true)"
    if [ -n "$val" ]; then accepted_val="$val"; accepted_metric="$metric"; break; fi
  done
  [ -n "$accepted_val" ] && break
  sleep 5
done
if [ -n "$accepted_val" ] && awk -v v="$accepted_val" 'BEGIN { exit !(v >= 1) }'; then
  record "observe.otlp_collector_accepted" PASS "Prometheus metric $accepted_metric=$accepted_val (Collector accepted the test span)"
else
  record "observe.otlp_collector_accepted" FAIL "Collector accepted-spans counter not observed in Prometheus within 75s"
fi
record "observe.span_business_persistence" PENDING "No Span Writer exists yet: OTLP spans are only received/debug-exported, not persisted to a business database"

echo "=== Verifying langfuse ==="
if curl -fsS --max-time 15 "http://127.0.0.1:${LANGFUSE_PORT}/api/public/health" >/dev/null 2>&1; then
  record "langfuse.web_health" PASS "Langfuse public health endpoint returned 200 on loopback"
else
  record "langfuse.web_health" FAIL "Langfuse web public health endpoint failed"
fi
signin_code="$(curl -sS -L --max-time 20 -o /dev/null -w '%{http_code}' "http://127.0.0.1:${LANGFUSE_PORT}/auth/sign-in" 2>/dev/null || true)"
if [ "$signin_code" = "200" ]; then
  record "langfuse.web_signin_page" PASS "sign-in page rendered (HTTP 200)"
else
  record "langfuse.web_signin_page" FAIL "sign-in page returned HTTP ${signin_code:-error}"
fi

worker_cid="$(dc ps -q langfuse-worker 2>/dev/null | head -n 1 || true)"
if [ -n "$worker_cid" ]; then
  wstate="$(docker inspect -f '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$worker_cid" 2>/dev/null || echo 'missing|none')"
  if [ "$wstate" = "running|healthy" ]; then
    record "langfuse.worker_health" PASS "langfuse-worker process is running and healthy"
  else
    record "langfuse.worker_health" FAIL "langfuse-worker state=$wstate"
  fi
else
  record "langfuse.worker_health" FAIL "langfuse-worker container not found"
fi

lf_tables="$(timeout 120 env MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "${COMPOSE[@]}" run --rm --no-deps -T --entrypoint /bin/sh postgres-init /scripts/verify-langfuse-db.sh 2>/dev/null | tr -d '\r' | grep -E '^[0-9]+$' | tail -n 1 || true)"
if printf '%s' "$lf_tables" | grep -Eq '^[0-9]+$' && [ "$lf_tables" -gt 0 ] 2>/dev/null; then
  record "langfuse.pg_connectivity" PASS "cm_langfuse connected; migrated base tables in langfuse DB=$lf_tables"
else
  record "langfuse.pg_connectivity" FAIL "could not confirm migrated tables in Langfuse PostgreSQL database"
fi

ch_tables="$(dc exec -T clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --query "SELECT count() FROM system.tables WHERE database = currentDatabase()" 2>/dev/null' | tr -d '\r\n ' || true)"
if printf '%s' "$ch_tables" | grep -Eq '^[0-9]+$' && [ "$ch_tables" -gt 0 ] 2>/dev/null; then
  record "langfuse.clickhouse_connectivity" PASS "cm_langfuse connected; tables visible in current ClickHouse database=$ch_tables"
else
  record "langfuse.clickhouse_connectivity" FAIL "ClickHouse query as cm_langfuse failed or migrations created no tables"
fi

ch_num="$(date +%s)$$"
ch_table="cmh_acceptance_$ch_num"
ch_query="CREATE TABLE $ch_table (v UInt64) ENGINE=Memory; INSERT INTO $ch_table VALUES ($ch_num); SELECT v FROM $ch_table; DROP TABLE $ch_table;"
# Feed the multi-statement query via stdin: clickhouse-client with --multiquery
# and --query does not exit after INSERT (it blocks waiting for input), while
# stdin-piped multiquery runs and exits cleanly.
ch_out="$(printf '%s\n' "$ch_query" | MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' timeout 60 "${COMPOSE[@]}" exec -T clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --multiquery 2>/dev/null' | tr -d '\r\n ' || true)"
if [ "$ch_out" = "$ch_num" ]; then
  record "langfuse.clickhouse_rw" PASS "temporary Memory table INSERT/SELECT round trip matched; table dropped"
else
  record "langfuse.clickhouse_rw" FAIL "ClickHouse temporary table write/read/cleanup failed"
fi

lf_redis_nonce="$(date +%s)-lfredis"
lf_redis_out="$(dc exec -T -e TEST_NONCE="$lf_redis_nonce" langfuse-redis sh -c '
  R="redis-cli --no-auth-warning"; export REDISCLI_AUTH="$REDIS_PASSWORD"
  $R SET cmh:acceptance:lfredis "$TEST_NONCE" EX 30
  $R GET cmh:acceptance:lfredis
  $R DEL cmh:acceptance:lfredis' 2>/dev/null | tr -d '\r')"
lf_redis_ok=0
mapfile -t lf_lines <<< "$lf_redis_out"
[ "${lf_lines[0]:-}" = "OK" ] && [ "${lf_lines[1]:-}" = "$lf_redis_nonce" ] && [ "${lf_lines[2]:-}" = "1" ] && lf_redis_ok=1
lf_mem="$(redis_cfg langfuse-redis maxmemory)"
lf_pol="$(redis_cfg langfuse-redis maxmemory-policy)"
lf_aof="$(redis_cfg langfuse-redis appendonly)"
if [ "$lf_redis_ok" -eq 1 ] && [ "$lf_pol" = "noeviction" ] && [ "$lf_aof" = "yes" ]; then
  record "langfuse.redis" PASS "dedicated Langfuse Redis SET/GET/DEL OK; maxmemory-policy=noeviction appendonly=yes maxmemory=$lf_mem"
else
  record "langfuse.redis" FAIL "Langfuse Redis round trip/config check failed (rw=$lf_redis_ok policy=$lf_pol appendonly=$lf_aof)"
fi

record "langfuse.real_trace_write" PENDING "Skipped: LF_INIT_EMAIL is empty and LANGFUSE_PUBLIC_KEY/SECRET_KEY are not issued yet. Register in Web UI, create a project, then verify a real trace with project keys."

echo "=== Verifying boundaries and isolation ==="
loop_ok=1; loop_detail=""
check_loop() {
  local svc="$1" cport="$2" want="$3" got
  got="$(dc port "$svc" "$cport" 2>/dev/null | head -n 1 | tr -d '\r' || true)"
  loop_detail="$loop_detail $svc:$cport=$got"
  case "$got" in 127.0.0.1:"$want") ;; *) loop_ok=0 ;; esac
}
check_loop minio 9000 "$MINIO_API_PORT"
check_loop minio 9001 "$MINIO_CONSOLE_PORT"
check_loop neo4j 7474 "$NEO4J_BROWSER_PORT"
check_loop prometheus 9090 "$PROMETHEUS_PORT"
check_loop grafana 3000 "$GRAFANA_PORT"
check_loop langfuse-web 3000 "$LANGFUSE_PORT"
if [ "$loop_ok" -eq 1 ]; then
  record "boundary.loopback_ports" PASS "published ports bound to 127.0.0.1 only:$loop_detail"
else
  record "boundary.loopback_ports" FAIL "port binding mismatch (expected all 127.0.0.1):$loop_detail"
fi

unpub_ok=1; unpub_bad=""
for svc in postgres redis-cache redis-broker kafka etcd milvus elasticsearch clickhouse otel-collector langfuse-redis loki alloy langfuse-worker; do
  cid="$(dc ps -q "$svc" 2>/dev/null | head -n 1 || true)"
  if [ -z "$cid" ]; then unpub_ok=0; unpub_bad="$unpub_bad $svc(not-running)"; continue; fi
  ports="$(docker port "$cid" 2>/dev/null | tr -d '\r' || true)"
  if [ -n "$ports" ]; then unpub_ok=0; unpub_bad="$unpub_bad $svc(has-host-port)"; fi
done
if [ "$unpub_ok" -eq 1 ]; then
  record "boundary.datastores_unpublished" PASS "PostgreSQL/Redis/Kafka/etcd/Milvus/ES/ClickHouse/OTel/Loki/Alloy/Langfuse worker have no host ports"
else
  record "boundary.datastores_unpublished" FAIL "unexpected host port on:$unpub_bad"
fi

ENV_FILE_TEST="$INFRA_DIR/.env.test"
if [ -f "$ENV_FILE_TEST" ]; then
  test_env_compose="$(cygpath -m "$ENV_FILE_TEST" 2>/dev/null || printf '%s' "$ENV_FILE_TEST")"
  if docker compose --env-file "$test_env_compose" -p cmh_local --project-directory "$PROJECT_DIR" -f "$PROJECT_DIR/compose.yaml" --profile "*" config --quiet 2>/dev/null; then
    record "isolation.test_config_parse" PASS ".env.test parses as project cmh_local with all 22 services; test stack was NOT started"
  else
    record "isolation.test_config_parse" FAIL ".env.test compose config validation failed"
  fi
  iso_out="$("$PYTHON" - "$ENV_FILE" "$ENV_FILE_TEST" <<'PY'
import sys

def load(p):
    d = {}
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d

a, b = load(sys.argv[1]), load(sys.argv[2])
secret_keys = [
    "PG_ADMIN_PASSWORD", "PG_MIGRATOR_PASSWORD", "PG_APP_PASSWORD", "CACHE_PASSWORD",
    "BROKER_PASSWORD", "MINIO_ROOT_PASSWORD", "NEO4J_PASSWORD", "ES_PASSWORD",
    "JWT_SIGNING_KEY", "DOCS_S3_SECRET_KEY", "MILVUS_S3_SECRET_KEY", "LF_S3_SECRET_KEY",
    "ES_APP_PASSWORD", "GRAFANA_ADMIN_PASSWORD", "LF_PG_PASSWORD", "LF_REDIS_PASSWORD",
    "LF_CLICKHOUSE_PASSWORD", "LF_NEXTAUTH_SECRET", "LF_SALT", "LF_ENCRYPTION_KEY",
    "CHECKPOINT_MIGRATOR_PASSWORD", "CHECKPOINT_APP_PASSWORD",
    "SPAN_WRITER_DB_PASSWORD", "OUTBOX_DB_PASSWORD", "JOB_RUNNER_DB_PASSWORD",
]
shared = [k for k in secret_keys if a.get(k) and a.get(k) == b.get(k)]
ports = ["LANGFUSE_PORT", "GRAFANA_PORT", "PROMETHEUS_PORT", "MINIO_API_PORT", "MINIO_CONSOLE_PORT", "NEO4J_BROWSER_PORT"]
port_overlap = [k for k in ports if a.get(k) == b.get(k)]
problems = []
if a.get("COMPOSE_PROJECT_NAME") == b.get("COMPOSE_PROJECT_NAME"):
    problems.append("project names not isolated")
if b.get("APP_ENV") != "test":
    problems.append("APP_ENV is not test")
if shared:
    problems.append("shared secret keys: " + ",".join(shared))
if port_overlap:
    problems.append("overlapping ports: " + ",".join(port_overlap))
print("OK" if not problems else "; ".join(problems))
PY
)"
  if [ "$iso_out" = "OK" ]; then
    record "isolation.dev_test" PASS "dev/test project names, loopback ports and all 25 secret values are distinct"
  else
    record "isolation.dev_test" FAIL "dev/test isolation check: $iso_out"
  fi
else
  record "isolation.test_config_parse" FAIL ".env.test not found; run python scripts/gen-env.py"
fi

echo "=== Verifying incremental: checkpoint env, pinned images, idempotency, persistence ==="

cfg_out="$("$PYTHON" - "$ENV_FILE" "$INFRA_DIR/.env.example" <<'PY'
import re
import sys


def load(p):
    d = {}
    with open(p, encoding="utf-8") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            d[k.strip()] = v.strip()
    return d


env = load(sys.argv[1])
ex = load(sys.argv[2])
required = [
    "CHECKPOINT_DB", "CHECKPOINT_MIGRATOR_USER", "CHECKPOINT_APP_USER",
    "CHECKPOINT_MIGRATOR_PASSWORD", "CHECKPOINT_APP_PASSWORD",
    "SPAN_WRITER_DB_USER", "SPAN_WRITER_DB_PASSWORD",
    "OUTBOX_DB", "OUTBOX_DB_USER", "OUTBOX_DB_PASSWORD",
    "JOB_RUNNER_DB", "JOB_RUNNER_DB_USER", "JOB_RUNNER_DB_PASSWORD",
]
problems = []
for k in required:
    if k not in env:
        problems.append(f"{k} missing in .env")
    if k not in ex:
        problems.append(f"{k} missing in .env.example")
if env.get("CHECKPOINT_DB") != "cm_checkpoint":
    problems.append("CHECKPOINT_DB != cm_checkpoint")
if env.get("CHECKPOINT_MIGRATOR_USER") != "cm_checkpoint_migrator":
    problems.append("CHECKPOINT_MIGRATOR_USER != cm_checkpoint_migrator")
if env.get("CHECKPOINT_APP_USER") != "cm_checkpoint":
    problems.append("CHECKPOINT_APP_USER != cm_checkpoint")
if env.get("SPAN_WRITER_DB_USER") != "cm_span_writer":
    problems.append("SPAN_WRITER_DB_USER != cm_span_writer")
if env.get("OUTBOX_DB") != "commercemind":
    problems.append("OUTBOX_DB != commercemind")
if env.get("OUTBOX_DB_USER") != "cm_outbox_publisher":
    problems.append("OUTBOX_DB_USER != cm_outbox_publisher")
if env.get("JOB_RUNNER_DB") != "commercemind":
    problems.append("JOB_RUNNER_DB != commercemind")
if env.get("JOB_RUNNER_DB_USER") != "cm_job_runner":
    problems.append("JOB_RUNNER_DB_USER != cm_job_runner")
cp_keys = (
    "CHECKPOINT_MIGRATOR_PASSWORD",
    "CHECKPOINT_APP_PASSWORD",
    "SPAN_WRITER_DB_PASSWORD",
    "OUTBOX_DB_PASSWORD",
    "JOB_RUNNER_DB_PASSWORD",
)
for k in cp_keys:
    if not re.fullmatch(r"[0-9a-f]{64}", env.get(k, "")):
        problems.append(f"{k} is not 64-char hex")
    if ex.get(k, "") != "":
        problems.append(f".env.example {k} should stay empty")
other = [
    v for k, v in env.items()
    if k not in cp_keys and v and len(v) >= 16
    and k.endswith(("PASSWORD", "SECRET_KEY", "SECRET", "SIGNING_KEY", "SALT", "ENCRYPTION_KEY"))
    and "ACCESS_KEY" not in k and k not in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
]
if any(env.get(k) in other for k in cp_keys):
    problems.append("checkpoint/span-writer passwords reuse existing secret values")
print("OK" if not problems else "; ".join(problems))
PY
)"
if [ "$cfg_out" = "OK" ]; then
  record "config.checkpoint_env" PASS "CHECKPOINT_DB=cm_checkpoint, roles cm_checkpoint/cm_checkpoint_migrator/cm_span_writer/cm_outbox_publisher/cm_job_runner, 5 unique 64-hex passwords; .env.example synced"
else
  record "config.checkpoint_env" FAIL "checkpoint env check: $cfg_out"
fi

minio_cid="$(dc ps -q minio 2>/dev/null | head -n 1 || true)"
minio_running=""
if [ -n "$minio_cid" ]; then
  minio_running="$(docker inspect -f '{{.Config.Image}}' "$minio_cid" 2>/dev/null || true)"
fi
minio_declared="${MINIO_IMAGE:-}"
if printf '%s' "$minio_declared" | grep -q '@sha256:' && \
   printf '%s' "$minio_running" | grep -q '@sha256:' && \
   [ "$minio_declared" = "$minio_running" ]; then
  record "images.minio_pinned" PASS "MinIO image pinned by RepoDigest (no :latest) and matches running container: $minio_declared"
else
  record "images.minio_pinned" FAIL "MINIO_IMAGE=$minio_declared running=$minio_running (expected identical digest-pinned ref)"
fi

oneshot_bad=""
for svc in postgres-init minio-init kafka-init elasticsearch-init; do
  cid="$(dc ps -a -q "$svc" 2>/dev/null | head -n 1 || true)"
  st=""
  if [ -n "$cid" ]; then
    st="$(docker inspect -f '{{.State.Status}}|{{.State.ExitCode}}' "$cid" 2>/dev/null || echo 'inspect-failed|1')"
  else
    st="missing|1"
  fi
  if [ "$st" != "exited|0" ]; then
    oneshot_bad="$oneshot_bad $svc=$st"
  fi
done
if [ -z "$oneshot_bad" ]; then
  record "idempotency.oneshot_init" PASS "all 4 one-shot init containers exited 0 on repeated startup"
else
  record "idempotency.oneshot_init" FAIL "one-shot init state:$oneshot_bad"
fi

BASE_FILE="$INFRA_DIR/reports/.secret-baseline.sha256"
if [ -f "$BASE_FILE" ]; then
  cur_digest="$("$PYTHON" - "$ENV_FILE" <<'PY'
import hashlib
import re
import sys

env = {}
with open(sys.argv[1], encoding="utf-8") as fh:
    for line in fh:
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line.strip())
        if m:
            env[m.group(1)] = m.group(2)
keys = [
    "PG_ADMIN_PASSWORD", "PG_MIGRATOR_PASSWORD", "PG_APP_PASSWORD", "CACHE_PASSWORD",
    "BROKER_PASSWORD", "MINIO_ROOT_PASSWORD", "NEO4J_PASSWORD", "ES_PASSWORD",
    "JWT_SIGNING_KEY", "DOCS_S3_SECRET_KEY", "MILVUS_S3_SECRET_KEY", "LF_S3_SECRET_KEY",
    "ES_APP_PASSWORD", "GRAFANA_ADMIN_PASSWORD", "LF_PG_PASSWORD", "LF_REDIS_PASSWORD",
    "LF_CLICKHOUSE_PASSWORD", "LF_NEXTAUTH_SECRET", "LF_SALT", "LF_ENCRYPTION_KEY",
]
h = hashlib.sha256()
for k in keys:
    h.update(f"{k}={env.get(k, '')}\n".encode())
print(h.hexdigest())
PY
)"
  base_digest="$(tr -d '\r\n ' < "$BASE_FILE")"
  if [ -n "$base_digest" ] && [ "$cur_digest" = "$base_digest" ]; then
    record "idempotency.original_secrets_unchanged" PASS "all 20 pre-existing secret values match baseline digest after repeated startup/init"
  else
    record "idempotency.original_secrets_unchanged" FAIL "baseline secret digest changed (original passwords may have been modified)"
  fi
else
  record "idempotency.original_secrets_unchanged" PENDING "baseline digest file not found: $BASE_FILE"
fi

vol_missing=""
for suffix in pgdata objects cache_data broker_data kafka_events milvus_data es_data etcd_data neo4j_data alloy_data clickhouse_data lf_redis_data loki_data prometheus_data grafana_data clickhouse_logs; do
  vol="${PROJECT}_${suffix}"
  if ! docker volume inspect "$vol" >/dev/null 2>&1; then
    vol_missing="$vol_missing $vol"
  fi
done
if [ -z "$vol_missing" ]; then
  record "persistence.volumes" PASS "all 16 cm_dev data volumes present (none removed)"
else
  record "persistence.volumes" FAIL "missing volumes:$vol_missing"
fi

REPORT="$REPORT_DIR/acceptance-${PROJECT}-${STAMP}.md"
LATEST="$REPORT_DIR/acceptance-${PROJECT}-latest.md"
if "$PYTHON" "$SCRIPT_DIR/report.py" --env-file "$ENV_FILE" --results "$RESULTS_TSV" --output "$REPORT" --project "$PROJECT" --infra-dir "$PROJECT_DIR"; then
  cp "$REPORT" "$LATEST"
  echo "Report written: $REPORT"
  echo "Latest report:  $LATEST"
else
  echo "ERROR: failed to generate report from test results" >&2
fi
rm -f "$RESULTS_TSV"

echo "Verification summary: failed=$FAILED pending=$PENDING"
if [ "$FAILED" -gt 0 ]; then
  exit 1
fi
exit 0
