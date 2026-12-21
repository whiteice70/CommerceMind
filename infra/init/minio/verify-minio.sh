#!/bin/sh
# MinIO acceptance: own-bucket read/write, cross-bucket denial, anonymous denial.
# Output: PASS|check|detail or FAIL|check|detail. No secrets in output.
set -u

fail=0
report() {
  if [ "$1" = "PASS" ]; then
    echo "PASS|$2|$3"
  else
    echo "FAIL|$2|$3"
    fail=1
  fi
}

tmp="${TMPDIR:-/tmp}/cm-mc-verify-$$"
mkdir -p "$tmp"
chmod 700 "$tmp"
nonce="$(date +%s)-$$"

docs_probe="_cmh_verify_${nonce}_docs.txt"
milvus_probe="_cmh_verify_${nonce}_milvus.txt"
lf_probe="_cmh_verify_${nonce}_lf.txt"
docs_write="_cmh_verify_${nonce}_docs_write.txt"
milvus_write="_cmh_verify_${nonce}_milvus_write.txt"
lf_write="_cmh_verify_${nonce}_lf_write.txt"

MC="mc --config-dir $tmp"
cleanup() {
  $MC rm --force \
    "cmroot/cm-documents/$docs_probe" "cmroot/cm-vectors/$milvus_probe" "cmroot/cm-langfuse/$lf_probe" \
    "cmroot/cm-documents/$docs_write" "cmroot/cm-vectors/$milvus_write" "cmroot/cm-langfuse/$lf_write" \
    >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT

if ! $MC alias set cmroot "$MINIO_ENDPOINT" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null 2>&1; then
  report FAIL "minio.root_login" "root alias/authentication failed"
  exit 1
fi

printf 'cm-docs-%s' "$nonce" > "$tmp/docs.txt"
printf 'cm-milvus-%s' "$nonce" > "$tmp/milvus.txt"
printf 'cm-langfuse-%s' "$nonce" > "$tmp/lf.txt"
$MC cp "$tmp/docs.txt" "cmroot/cm-documents/$docs_probe" >/dev/null 2>&1 || report FAIL "minio.root_seed_docs" "could not seed probe object"
$MC cp "$tmp/milvus.txt" "cmroot/cm-vectors/$milvus_probe" >/dev/null 2>&1 || report FAIL "minio.root_seed_milvus" "could not seed probe object"
$MC cp "$tmp/lf.txt" "cmroot/cm-langfuse/$lf_probe" >/dev/null 2>&1 || report FAIL "minio.root_seed_lf" "could not seed probe object"

$MC alias set docs "$MINIO_ENDPOINT" "$DOCS_S3_ACCESS_KEY" "$DOCS_S3_SECRET_KEY" >/dev/null 2>&1 \
  && report PASS "minio.docs_login" "cm-docs alias authenticated" \
  || report FAIL "minio.docs_login" "cm-docs authentication failed"
$MC alias set milvus "$MINIO_ENDPOINT" "$MILVUS_S3_ACCESS_KEY" "$MILVUS_S3_SECRET_KEY" >/dev/null 2>&1 \
  && report PASS "minio.milvus_login" "cm-milvus alias authenticated" \
  || report FAIL "minio.milvus_login" "cm-milvus authentication failed"
$MC alias set lf "$MINIO_ENDPOINT" "$LF_S3_ACCESS_KEY" "$LF_S3_SECRET_KEY" >/dev/null 2>&1 \
  && report PASS "minio.lf_login" "cm-lf alias authenticated" \
  || report FAIL "minio.lf_login" "cm-lf authentication failed"

[ "$($MC cat "docs/cm-documents/$docs_probe" 2>/dev/null)" = "cm-docs-$nonce" ] \
  && report PASS "minio.docs_read_own" "cm-docs read cm-documents probe object" \
  || report FAIL "minio.docs_read_own" "cm-docs could not read cm-documents"
if $MC cp "$tmp/docs.txt" "docs/cm-documents/$docs_write" >/dev/null 2>&1 && \
   [ "$($MC cat "docs/cm-documents/$docs_write" 2>/dev/null)" = "cm-docs-$nonce" ]; then
  report PASS "minio.docs_write_own" "cm-docs wrote and read back cm-documents"
else
  report FAIL "minio.docs_write_own" "cm-docs write failed in cm-documents"
fi

[ "$($MC cat "milvus/cm-vectors/$milvus_probe" 2>/dev/null)" = "cm-milvus-$nonce" ] \
  && report PASS "minio.milvus_read_own" "cm-milvus read cm-vectors probe object" \
  || report FAIL "minio.milvus_read_own" "cm-milvus could not read cm-vectors"
if $MC cp "$tmp/milvus.txt" "milvus/cm-vectors/$milvus_write" >/dev/null 2>&1 && \
   [ "$($MC cat "milvus/cm-vectors/$milvus_write" 2>/dev/null)" = "cm-milvus-$nonce" ]; then
  report PASS "minio.milvus_write_own" "cm-milvus wrote and read back cm-vectors"
else
  report FAIL "minio.milvus_write_own" "cm-milvus write failed in cm-vectors"
fi

[ "$($MC cat "lf/cm-langfuse/$lf_probe" 2>/dev/null)" = "cm-langfuse-$nonce" ] \
  && report PASS "minio.lf_read_own" "cm-lf read cm-langfuse probe object" \
  || report FAIL "minio.lf_read_own" "cm-lf could not read cm-langfuse"
if $MC cp "$tmp/lf.txt" "lf/cm-langfuse/$lf_write" >/dev/null 2>&1 && \
   [ "$($MC cat "lf/cm-langfuse/$lf_write" 2>/dev/null)" = "cm-langfuse-$nonce" ]; then
  report PASS "minio.lf_write_own" "cm-lf wrote and read back cm-langfuse"
else
  report FAIL "minio.lf_write_own" "cm-lf write failed in cm-langfuse"
fi

if $MC cat "docs/cm-vectors/$milvus_probe" >/dev/null 2>&1; then
  report FAIL "minio.docs_denied_vectors" "cm-docs unexpectedly read cm-vectors"
else
  report PASS "minio.docs_denied_vectors" "cm-docs cross-bucket read denied"
fi
if $MC cat "milvus/cm-documents/$docs_probe" >/dev/null 2>&1; then
  report FAIL "minio.milvus_denied_docs" "cm-milvus unexpectedly read cm-documents"
else
  report PASS "minio.milvus_denied_docs" "cm-milvus cross-bucket read denied"
fi
if $MC cat "lf/cm-documents/$docs_probe" >/dev/null 2>&1; then
  report FAIL "minio.lf_denied_docs" "cm-lf unexpectedly read cm-documents"
else
  report PASS "minio.lf_denied_docs" "cm-lf cross-bucket read denied"
fi

for bucket in cm-documents cm-vectors cm-langfuse; do
  case "$bucket" in
    cm-documents) obj="$docs_probe" ;;
    cm-vectors) obj="$milvus_probe" ;;
    *) obj="$lf_probe" ;;
  esac
  if curl -fsS --max-time 10 -o /dev/null "$MINIO_ENDPOINT/$bucket/$obj" >/dev/null 2>&1; then
    report FAIL "minio.anonymous_denied_${bucket}" "anonymous GET succeeded on $bucket"
  else
    report PASS "minio.anonymous_denied_${bucket}" "anonymous GET denied on $bucket"
  fi
done

persist_val="$($MC cat "cmroot/cm-documents/_cmh_persist_marker" 2>/dev/null || true)"
case "$persist_val" in
  cmh-persist-*)
    report PASS "minio.persist_marker" "pre-existing persistence marker survived init/restart in cm-documents"
    ;;
  *)
    report FAIL "minio.persist_marker" "persistence marker missing in cm-documents"
    ;;
esac

exit "$fail"
