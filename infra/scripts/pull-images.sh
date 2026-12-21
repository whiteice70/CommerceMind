#!/usr/bin/env bash
# Dify-style compose pull: Docker Compose pulls all missing service images with its own progress UI.
# Local minio/minio:latest is reused (it already contains mc/sh); minio services are skipped so a
# registry/mirror 403 on that image cannot abort the other pulls.
set -euo pipefail
cd "$(dirname "$0")/.."

ENV_FILE="${ENV_FILE:-.env}"
PROJECT="$(sed -n 's/^COMPOSE_PROJECT_NAME=//p' "$ENV_FILE" | tail -n 1 | tr -d '\r')"
PROJECT="${PROJECT:-cm_dev}"
MINIO_IMG="$(sed -n 's/^MINIO_IMAGE=//p' "$ENV_FILE" | tail -n 1 | tr -d '\r')"
compose=(docker compose --env-file "$ENV_FILE" -p "$PROJECT" --project-directory "$(pwd)" -f compose.yaml --profile "*")

if [ "${1:-}" = "--check" ]; then
  "${compose[@]}" config --images | sort -u
  exit 0
fi

services="$("${compose[@]}" config --services)"
if [ -n "$MINIO_IMG" ] && docker image inspect "$MINIO_IMG" >/dev/null 2>&1; then
  echo "[INFO] local $MINIO_IMG found; skipping minio/minio-init pull"
  pull_services="$(printf '%s\n' "$services" | grep -vx -e minio -e minio-init)"
else
  pull_services="$services"
fi

# shellcheck disable=SC2086
"${compose[@]}" pull $pull_services
echo "All missing images pulled. Next: bash scripts/preflight.sh && bash scripts/start.sh core"
