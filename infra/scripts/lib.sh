#!/usr/bin/env bash
# Shared helpers for CommerceMind infra scripts (run from Git Bash / WSL bash).
# shellcheck shell=bash

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INFRA_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="${ENV_FILE:-$INFRA_DIR/.env}"

if [ ! -f "$ENV_FILE" ]; then
  echo "ERROR: env file not found: $ENV_FILE" >&2
  echo "Run: python $SCRIPT_DIR/gen-env.py" >&2
  exit 1
fi
ENV_FILE="$(cd "$(dirname "$ENV_FILE")" && pwd)/$(basename "$ENV_FILE")"

set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

PROJECT="${COMPOSE_PROJECT_NAME:?COMPOSE_PROJECT_NAME is required in $ENV_FILE}"
PROJECT_DIR="$(cygpath -m "$INFRA_DIR" 2>/dev/null || printf '%s' "$INFRA_DIR")"
ENV_FILE_COMPOSE="$(cygpath -m "$ENV_FILE" 2>/dev/null || printf '%s' "$ENV_FILE")"

COMPOSE=(docker compose --env-file "$ENV_FILE_COMPOSE" -p "$PROJECT" --project-directory "$PROJECT_DIR" -f "$PROJECT_DIR/compose.yaml")
# Git Bash (MSYS2) auto-converts leading-slash args like /bin/sh and /scripts/x.sh
# into Windows paths (e.g. D:/workbuddy), which breaks `docker compose run/exec`.
# Disable that conversion for every compose invocation. Harmless on WSL/Linux.
dc() { MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "${COMPOSE[@]}" "$@"; }

if command -v python >/dev/null 2>&1; then PYTHON="python"; else PYTHON="python3"; fi

now_iso() { date -u +%Y-%m-%dT%H:%M:%SZ; }
