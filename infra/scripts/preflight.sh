#!/usr/bin/env bash
# Environment preflight: versions, context, projects, volumes, resources, ports.
# Does not print environment values or secrets.
set -euo pipefail
# shellcheck source=lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

echo "=== CommerceMind infra preflight ($(now_iso)) ==="
echo "Project: $PROJECT"
echo "Env file: $ENV_FILE_COMPOSE"
echo "Compose file: $PROJECT_DIR/compose.yaml"
echo

echo "--- Docker / Compose ---"
echo "context: $(docker context show 2>/dev/null || echo unavailable)"
docker version --format 'client={{.Client.Version}} server={{.Server.Version}} engine_os={{.Server.Os}} arch={{.Server.Arch}}' 2>/dev/null || docker version || true
docker compose version || true
echo

echo "--- Existing Compose projects (same-name project must be inspected before takeover) ---"
docker compose ls -a 2>/dev/null || true
if docker compose ls -a 2>/dev/null | awk 'NR>1 {print $1}' | grep -qx "$PROJECT"; then
  echo "WARNING: Compose project '$PROJECT' already exists. Verify its working directory, volumes and credential source before continuing."
fi
echo

echo "--- Existing Docker volumes (names only) ---"
docker volume ls --format '{{.Name}}' 2>/dev/null || true
echo

echo "--- Docker engine resources ---"
mem_bytes="$(docker info --format '{{.MemTotal}}' 2>/dev/null || echo 0)"
mem_gib="$(awk -v b="$mem_bytes" 'BEGIN { if (b > 0) printf "%.1f", b/1024/1024/1024; else print "0" }')"
echo "engine_memory_total_gib=$mem_gib (Docker Desktop WSL2 VM limit; host is not modified by these scripts)"
echo "engine_cpus=$(docker info --format '{{.NCPU}}' 2>/dev/null || echo '?')"
df -h "$PROJECT_DIR" 2>/dev/null | tail -n 1 || true
if awk -v m="$mem_gib" 'BEGIN { exit !(m > 0 && m < 12) }'; then
  echo "WARNING: Docker engine memory is below 12 GiB. Start groups sequentially; scripts pause when estimated free memory is below 2 GiB."
fi
echo

echo "--- WSL status (optional; skipped by default to avoid triggering WSL proxy warnings) ---"
if [ "${CHECK_WSL:-0}" = "1" ] && command -v wsl.exe >/dev/null 2>&1; then
  (timeout 8 wsl.exe --status 2>/dev/null | head -n 8 || true)
  echo "-- distributions --"
  (timeout 8 wsl.exe --list --verbose 2>/dev/null | head -n 12 || true)
else
  echo "WSL CLI check skipped. Docker context=$(docker context show 2>/dev/null || echo unknown), engine_os=$(docker info --format '{{.OSType}}' 2>/dev/null || echo unknown)."
  echo "Run 'wsl.exe --status' manually if distro details are needed (or CHECK_WSL=1 bash scripts/preflight.sh)."
fi
echo

echo "--- Env validation (no values printed) ---"
"$PYTHON" "$SCRIPT_DIR/gen-env.py" --check --env-file "$ENV_FILE"
echo

echo "--- Loopback port availability ($PROJECT) ---"
"$PYTHON" - "$LANGFUSE_PORT" "$GRAFANA_PORT" "$PROMETHEUS_PORT" "$MINIO_API_PORT" "$MINIO_CONSOLE_PORT" "$NEO4J_BROWSER_PORT" <<'PY'
import socket, sys
names = ["LANGFUSE_PORT", "GRAFANA_PORT", "PROMETHEUS_PORT", "MINIO_API_PORT", "MINIO_CONSOLE_PORT", "NEO4J_BROWSER_PORT"]
busy = 0
for name, port in zip(names, sys.argv[1:]):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", int(port)))
        print(f"FREE  {name}={port}")
    except OSError:
        busy += 1
        print(f"BUSY  {name}={port} (already listening; choose another free port in {name})")
    finally:
        s.close()
sys.exit(1 if busy else 0)
PY
echo
echo "Preflight complete. This is a readiness check, not a deployment result."
