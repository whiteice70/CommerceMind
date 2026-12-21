#!/bin/sh
# Milvus acceptance: temporary 1024-dim COSINE collection, insert/search round trip, drop.
# Runs inside the milvus container over its loopback REST API.
# Output: PASS|check|detail or FAIL|check|detail. Only this script's collection is dropped.
set -u

BASE="http://localhost:19530"
fail=0
name="cmh_acceptance_$(date +%s)_$$"
tmp="/tmp/cmh_milvus_$$"
mkdir -p "$tmp"

report() {
  if [ "$1" = "PASS" ]; then
    echo "PASS|$2|$3"
  else
    echo "FAIL|$2|$3"
    fail=1
  fi
}

post() {
  curl -sS -m 20 -X POST "$BASE$1" -H 'Content-Type: application/json' \
    --data-binary @"$2" 2>/dev/null || true
}
ok_code() {
  printf '%s' "$1" | grep -Eq '"code"[[:space:]]*:[[:space:]]*0'
}
drop_collection() {
  printf '{"collectionName":"%s"}' "$name" > "$tmp/drop.json"
  post "/v2/vectordb/collections/drop" "$tmp/drop.json"
}
cleanup() {
  drop_collection >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT

vec="0.5"
i=1
while [ "$i" -lt 1024 ]; do
  vec="$vec,0.01"
  i=$((i + 1))
done

cat > "$tmp/create.json" <<EOF
{"collectionName":"$name","schema":{"autoId":false,"enableDynamicField":false,"fields":[{"fieldName":"id","dataType":"Int64","isPrimary":true},{"fieldName":"vector","dataType":"FloatVector","elementTypeParams":{"dim":1024}}]},"indexParams":[{"fieldName":"vector","indexName":"vector_idx","metricType":"COSINE","params":{"index_type":"AUTOINDEX"}}]}
EOF
resp="$(post "/v2/vectordb/collections/create" "$tmp/create.json")"
if ok_code "$resp"; then
  report PASS "milvus.collection_create" "created temporary 1024-dim COSINE collection"
else
  report FAIL "milvus.collection_create" "create collection failed (response code not 0)"
  exit 1
fi

cat > "$tmp/insert.json" <<EOF
{"collectionName":"$name","data":[{"id":1,"vector":[$vec]},{"id":2,"vector":[$vec]}]}
EOF
resp="$(post "/v2/vectordb/entities/insert" "$tmp/insert.json")"
if ok_code "$resp"; then
  report PASS "milvus.insert" "inserted 2 test vectors (1024 dims)"
else
  report FAIL "milvus.insert" "insert failed (response code not 0)"
fi

printf '{"collectionName":"%s"}' "$name" > "$tmp/load.json"
post "/v2/vectordb/collections/load" "$tmp/load.json" >/dev/null

cat > "$tmp/search.json" <<EOF
{"collectionName":"$name","data":[[$vec]],"annsField":"vector","limit":3,"outputFields":["id"],"searchParams":{"metricType":"COSINE","params":{}}}
EOF
found=0
tries=0
resp=""
while [ "$tries" -lt 30 ]; do
  resp="$(post "/v2/vectordb/entities/search" "$tmp/search.json")"
  if ok_code "$resp" && printf '%s' "$resp" | grep -Eq '"id"[[:space:]]*:[[:space:]]*1'; then
    found=1
    break
  fi
  tries=$((tries + 1))
  sleep 2
done
if [ "$found" -eq 1 ]; then
  report PASS "milvus.search_roundtrip" "searched 1024-dim COSINE vector and recovered id=1"
else
  report FAIL "milvus.search_roundtrip" "search did not return id=1 within retry window"
fi

resp="$(drop_collection)"
if ok_code "$resp"; then
  report PASS "milvus.cleanup" "dropped only temporary collection $name"
else
  report FAIL "milvus.cleanup" "could not drop temporary collection $name"
fi
trap - EXIT
rm -rf "$tmp"
exit "$fail"
