#!/bin/sh
# Idempotent MinIO bootstrap: private buckets, scoped policies, one user per purpose.
# Existing buckets, policies and users are left untouched; secrets are never printed.
set -eu

tmp="${TMPDIR:-/tmp}/cm-mc-init-$$"
mkdir -p "$tmp"
chmod 700 "$tmp"
cleanup() { rm -rf "$tmp"; }
trap cleanup EXIT

MC="mc --config-dir $tmp"
$MC alias set cmroot "$MINIO_ENDPOINT" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null

ensure_bucket() {
  bucket="$1"
  if $MC ls "cmroot/$bucket" >/dev/null 2>&1; then
    return 0
  fi
  $MC mb "cmroot/$bucket" >/dev/null
  $MC anonymous set none "cmroot/$bucket" >/dev/null
}

ensure_user() {
  user="$1"
  secret="$2"
  policy="$3"
  policy_file="$4"

  if ! $MC admin policy info cmroot "$policy" >/dev/null 2>&1; then
    $MC admin policy create cmroot "$policy" "/policies/$policy_file" >/dev/null
  fi

  if ! $MC admin user info cmroot "$user" >/dev/null 2>&1; then
    $MC admin user add cmroot "$user" "$secret" >/dev/null
  fi

  # Already-attached policies may return non-zero on some mc versions.
  $MC admin policy attach cmroot "$policy" --user "$user" >/dev/null 2>&1 || true
}

check_user() {
  alias="$1"
  user="$2"
  secret="$3"
  bucket="$4"
  if ! $MC alias set "$alias" "$MINIO_ENDPOINT" "$user" "$secret" >/dev/null 2>&1 || \
     ! $MC ls "$alias/$bucket" >/dev/null 2>&1; then
    echo "ERROR: S3 user '$user' cannot authenticate or access bucket '$bucket'." >&2
    echo "       If the user already existed with another secret, restore the original .env value." >&2
    echo "       This script never resets existing passwords and never deletes volumes." >&2
    exit 1
  fi
}

ensure_bucket cm-documents
ensure_bucket cm-vectors
ensure_bucket cm-langfuse

ensure_user "$DOCS_S3_ACCESS_KEY" "$DOCS_S3_SECRET_KEY" "cm-docs-policy" "cm-docs-policy.json"
ensure_user "$MILVUS_S3_ACCESS_KEY" "$MILVUS_S3_SECRET_KEY" "cm-milvus-policy" "cm-milvus-policy.json"
ensure_user "$LF_S3_ACCESS_KEY" "$LF_S3_SECRET_KEY" "cm-lf-policy" "cm-lf-policy.json"

check_user checkdocs "$DOCS_S3_ACCESS_KEY" "$DOCS_S3_SECRET_KEY" cm-documents
check_user checkmilvus "$MILVUS_S3_ACCESS_KEY" "$MILVUS_S3_SECRET_KEY" cm-vectors
check_user checklf "$LF_S3_ACCESS_KEY" "$LF_S3_SECRET_KEY" cm-langfuse

echo "MinIO initialization complete (idempotent; existing buckets/policies/users preserved)."
