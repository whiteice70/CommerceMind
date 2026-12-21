#!/bin/bash
# Elasticsearch acceptance: cluster health, cm_search write/read, out-of-scope index denial.
# Output: PASS|check|detail or FAIL|check|detail. Temporary indices are cleaned up.
set -u

ADMIN=(-u "$ES_ADMIN_USER:$ES_ADMIN_PASSWORD")
APP=(-u "$ES_APP_USER:$ES_APP_PASSWORD")
fail=0

report() {
  if [ "$1" = "PASS" ]; then
    echo "PASS|$2|$3"
  else
    echo "FAIL|$2|$3"
    fail=1
  fi
}

nonce="$(date +%s)-$$"
idx="cm-acceptance-$nonce"
other="other-acceptance-$nonce"

cleanup() {
  curl -sS -X DELETE "${ADMIN[@]}" "$ES_URL/$idx" >/dev/null 2>&1 || true
  curl -sS -X DELETE "${ADMIN[@]}" "$ES_URL/$other" >/dev/null 2>&1 || true
}
trap cleanup EXIT

health="$(curl -fsS --max-time 15 "${ADMIN[@]}" "$ES_URL/_cluster/health?wait_for_status=yellow&timeout=30s" 2>/dev/null || true)"
if printf '%s' "$health" | grep -Eq '"status":"(green|yellow)"'; then
  report PASS "es.cluster_health" "authenticated cluster health is yellow/green"
else
  report FAIL "es.cluster_health" "cluster health request failed or status not yellow/green"
fi

if curl -fsS --max-time 10 "${APP[@]}" "$ES_URL/_security/_authenticate" 2>/dev/null | grep -q "\"username\":\"$ES_APP_USER\""; then
  report PASS "es.app_login" "$ES_APP_USER authenticated"
else
  report FAIL "es.app_login" "$ES_APP_USER authentication failed"
fi

if curl -fsS -X PUT "${APP[@]}" -H 'Content-Type: application/json' \
  "$ES_URL/$idx" -d '{"settings":{"number_of_shards":1,"number_of_replicas":0}}' >/dev/null 2>&1; then
  report PASS "es.create_index" "$ES_APP_USER created temporary index $idx"
else
  report FAIL "es.create_index" "could not create $idx as $ES_APP_USER"
fi

if curl -fsS -X PUT "${APP[@]}" -H 'Content-Type: application/json' \
  "$ES_URL/$idx/_doc/1?refresh=true" -d "{\"nonce\":\"$nonce\",\"service\":\"cm-acceptance\"}" >/dev/null 2>&1; then
  doc="$(curl -fsS "${APP[@]}" "$ES_URL/$idx/_doc/1" 2>/dev/null || true)"
  if printf '%s' "$doc" | grep -q "$nonce"; then
    report PASS "es.write_read" "indexed and read back temporary document"
  else
    report FAIL "es.write_read" "document read-back mismatch"
  fi
else
  report FAIL "es.write_read" "document write failed"
fi

if curl -fsS -X PUT "${ADMIN[@]}" -H 'Content-Type: application/json' \
  "$ES_URL/$other" -d '{"settings":{"number_of_shards":1,"number_of_replicas":0}}' >/dev/null 2>&1; then
  code="$(curl -sS -o /dev/null -w '%{http_code}' "${APP[@]}" "$ES_URL/$other/_search")"
  if [ "$code" = "403" ]; then
    report PASS "es.denied_out_of_scope_index" "$ES_APP_USER denied on $other (HTTP 403)"
  else
    report FAIL "es.denied_out_of_scope_index" "expected HTTP 403 on $other, got $code"
  fi
else
  report FAIL "es.denied_out_of_scope_index" "could not create control index $other"
fi

cleanup
trap - EXIT
exit "$fail"
