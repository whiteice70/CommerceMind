#!/usr/bin/env python3
"""Manage the isolated cmh_local PostgreSQL test stack for M0-02+.

Uses the existing infra/compose.yaml with infra/.env.test plus a test-only
port override (deploy/compose.test.yaml). It never touches the cm_dev stack
and never removes Docker volumes.

Commands: up | stop | status
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INFRA_DIR = ROOT / "infra"
ENV_TEST = INFRA_DIR / ".env.test"
ENV_DEV = INFRA_DIR / ".env"
OVERRIDE = ROOT / "deploy" / "compose.test.yaml"
PROJECT = "cmh_local"
TEST_PORT = int(os.environ.get("PG_TEST_PORT", "15432"))


def _read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def _compose() -> list[str]:
    return [
        "docker",
        "compose",
        "--env-file",
        str(ENV_TEST),
        "-p",
        PROJECT,
        "--project-directory",
        str(INFRA_DIR),
        "-f",
        str(INFRA_DIR / "compose.yaml"),
        "-f",
        str(OVERRIDE),
        "--profile",
        "core",
    ]


def _run(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _guard() -> None:
    if not ENV_TEST.exists():
        raise SystemExit("ERROR: infra/.env.test not found")
    if not OVERRIDE.exists():
        raise SystemExit("ERROR: deploy/compose.test.yaml not found")
    test_env = _read_env(ENV_TEST)
    if test_env.get("COMPOSE_PROJECT_NAME") != PROJECT or test_env.get("APP_ENV") != "test":
        raise SystemExit("ERROR: infra/.env.test is not marked as cmh_local/test")
    dev_env = _read_env(ENV_DEV)
    if dev_env.get("COMPOSE_PROJECT_NAME") == PROJECT:
        raise SystemExit("ERROR: dev env unexpectedly shares the test project name")


def _compose_ps_q(service: str) -> str:
    completed = _run(_compose() + ["ps", "-q", service], timeout=60)
    return completed.stdout.strip().splitlines()[0] if completed.stdout.strip() else ""


def _health(cid: str) -> str:
    completed = _run(
        ["docker", "inspect", "-f", "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}", cid],
        timeout=30,
    )
    return completed.stdout.strip()


def _wait_healthy(service: str, timeout: int = 90) -> tuple[bool, str]:
    cid = _compose_ps_q(service)
    if not cid:
        return False, "container not found"
    deadline = time.time() + timeout
    status = "unknown"
    while time.time() < deadline:
        status = _health(cid)
        if status == "healthy":
            return True, status
        if status in {"unhealthy", "exited", "dead"}:
            return False, status
        time.sleep(1)
    return False, status


def _cmd_up(with_redis: bool = False) -> int:
    _guard()
    config_check = _run(_compose() + ["config", "--quiet"], timeout=60)
    if config_check.returncode != 0:
        print("ERROR: compose test override config invalid", file=sys.stderr)
        print(config_check.stderr.strip()[:500], file=sys.stderr)
        return 2

    services = ["postgres"]
    if with_redis:
        services.append("redis-cache")
    started = _run(_compose() + ["up", "-d", *services], timeout=180)
    if started.returncode != 0:
        print("ERROR: failed to start cmh_local services: " + ",".join(services), file=sys.stderr)
        print((started.stderr or started.stdout).strip()[-800:], file=sys.stderr)
        return 1

    for service in services:
        healthy, status = _wait_healthy(service)
        if not healthy:
            print(f"ERROR: cmh_local {service} is {status}", file=sys.stderr)
            return 1

    init = _run(_compose() + ["run", "--rm", "--no-deps", "-T", "postgres-init"], timeout=180)
    if init.returncode != 0:
        print("ERROR: cmh_local postgres-init failed", file=sys.stderr)
        print((init.stderr or init.stdout).strip()[-800:], file=sys.stderr)
        return 1

    print(
        f"teststack up: project={PROJECT} services={','.join(services)} "
        f"host=127.0.0.1 pg_port={TEST_PORT} status=healthy init=ok"
        + (" redis_port=16379" if with_redis else "")
    )
    return 0


def _cmd_stop(with_redis: bool = False) -> int:
    _guard()
    services = ["postgres"]
    # Stop redis-cache whenever a cmh_local container exists, even if the
    # caller omitted the flag, so no test service lingers.
    if with_redis or _compose_ps_q("redis-cache"):
        services.append("redis-cache")
    completed = _run(_compose() + ["stop", *services], timeout=90)
    if completed.returncode != 0:
        print("ERROR: failed to stop cmh_local services: " + ",".join(services), file=sys.stderr)
        print((completed.stderr or completed.stdout).strip()[-500:], file=sys.stderr)
        return 1
    print(f"teststack stop: project={PROJECT} services={','.join(services)} (volumes preserved)")
    return 0


def _cmd_status() -> int:
    _guard()
    completed = _run(
        _compose() + ["ps", "-a", "--format", "table {{.Name}}\t{{.Service}}\t{{.Status}}\t{{.Ports}}"],
        timeout=60,
    )
    print(completed.stdout.rstrip())
    if completed.returncode != 0:
        print(completed.stderr.strip()[-500:], file=sys.stderr)
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["up", "stop", "status"])
    parser.add_argument(
        "--with-redis",
        action="store_true",
        help="also start/stop the isolated redis-cache service (host port 16379)",
    )
    args = parser.parse_args(argv)
    if args.action == "up":
        return _cmd_up(with_redis=args.with_redis)
    if args.action == "stop":
        return _cmd_stop(with_redis=args.with_redis)
    return _cmd_status()


if __name__ == "__main__":
    raise SystemExit(main())
