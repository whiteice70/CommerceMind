#!/usr/bin/env python3
"""Local environment preflight for CommerceMind V2.6.1.

Reports working directory, versions, port conflicts, resources and restricted
feature switches without printing environment secret values.
Exit codes: 0 = required checks pass, 1 = missing required item, 2 = bad args.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MIN_PYTHON = (3, 12)
REQUIRED_MODULES = [
    "fastapi",
    "uvicorn",
    "pydantic",
    "pydantic_settings",
    "httpx",
    "pytest",
]
REQUIRED_PATHS = [
    "backend/app/main.py",
    "scripts/verify.py",
]
FEATURE_ENV_DEFAULTS = {
    "MODEL_MODE": "fixture",
    "ALLOW_PAID_LLM": "0",
    "ENABLE_RERANK": "0",
    "ENABLE_LONG_MEMORY": "0",
}


def check_modules(module_names: list[str] | None = None) -> dict[str, bool]:
    names = list(REQUIRED_MODULES if module_names is None else module_names)
    result: dict[str, bool] = {}
    for name in names:
        try:
            result[name] = importlib.util.find_spec(name) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            result[name] = False
    return result


def check_python_version(py_version: tuple | None = None) -> tuple[bool, str]:
    version = tuple(py_version) if py_version is not None else tuple(sys.version_info[:3])
    major_minor = (version[0], version[1])
    text = ".".join(str(part) for part in version[:3])
    ok = major_minor >= MIN_PYTHON
    return ok, f"{text} (>= {MIN_PYTHON[0]}.{MIN_PYTHON[1]})"


def port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex((host, port)) == 0


def _safe_run(args: list[str], timeout: int = 6) -> str | None:
    try:
        completed = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def _docker_summary() -> dict:
    summary = {
        "cli": shutil.which("docker") is not None,
        "context": None,
        "server_version": None,
        "engine_mem_gib": None,
    }
    if not summary["cli"]:
        return summary
    summary["context"] = _safe_run(["docker", "context", "show"])
    summary["server_version"] = _safe_run(["docker", "info", "--format", "{{.ServerVersion}}"])
    mem_raw = _safe_run(["docker", "info", "--format", "{{.MemTotal}}"])
    if mem_raw:
        try:
            summary["engine_mem_gib"] = round(float(mem_raw) / 1024**3, 2)
        except ValueError:
            pass
    return summary


def _resource_summary() -> dict:
    usage = shutil.disk_usage(ROOT)
    return {
        "disk_free_gib": round(usage.free / 1024**3, 2),
        "disk_total_gib": round(usage.total / 1024**3, 2),
        "cpu_count": os.cpu_count(),
        "docker": _docker_summary(),
    }


def _feature_flags() -> dict[str, str]:
    return {key: os.environ.get(key, default) for key, default in FEATURE_ENV_DEFAULTS.items()}


def collect_report(
    target: str = "core",
    host: str = "127.0.0.1",
    port: int = 8080,
    required_modules: list[str] | None = None,
    required_paths: list[str] | None = None,
    python_version: tuple | None = None,
) -> dict:
    modules = check_modules(required_modules)
    missing_modules = [name for name, ok in modules.items() if not ok]

    paths = list(REQUIRED_PATHS if required_paths is None else required_paths)
    missing_paths = [item for item in paths if not (ROOT / item).exists()]

    py_ok, py_detail = check_python_version(python_version)
    used = port_in_use(host, port)

    checks = [
        {"name": "python_version", "ok": py_ok, "detail": py_detail},
        {
            "name": "required_modules",
            "ok": not missing_modules,
            "detail": "missing: " + (", ".join(missing_modules) if missing_modules else "none"),
        },
        {
            "name": "required_files",
            "ok": not missing_paths,
            "detail": "missing: " + (", ".join(missing_paths) if missing_paths else "none"),
        },
        {
            "name": "port",
            "ok": not used,
            "detail": f"{host}:{port} " + ("is already in use" if used else "is free"),
        },
    ]

    return {
        "target": target,
        "ok": all(item["ok"] for item in checks),
        "checks": checks,
        "required_modules": modules,
        "environment": {
            "cwd": str(Path.cwd()),
            "project_root": str(ROOT),
            "python_executable": sys.executable,
            "python_version": platform.python_version(),
            "platform": platform.platform(),
        },
        "resources": _resource_summary(),
        "restricted_features": _feature_flags(),
    }


def _print_human(report: dict) -> None:
    status = "OK" if report["ok"] else "FAILED"
    print(f"CommerceMind doctor target={report['target']} status={status}")
    env = report["environment"]
    print(f"cwd: {env['cwd']}")
    print(f"project_root: {env['project_root']}")
    print(f"python: {env['python_version']} ({env['python_executable']})")
    print(f"platform: {env['platform']}")
    for item in report["checks"]:
        mark = "PASS" if item["ok"] else "FAIL"
        print(f"[{mark}] {item['name']}: {item['detail']}")
    resources = report["resources"]
    docker = resources["docker"]
    print(
        "resources: "
        f"disk_free={resources['disk_free_gib']}GiB disk_total={resources['disk_total_gib']}GiB "
        f"cpus={resources['cpu_count']} docker_cli={docker['cli']} "
        f"docker_server={docker['server_version'] or 'unavailable'} "
        f"docker_context={docker['context'] or 'unavailable'} "
        f"engine_mem={docker['engine_mem_gib'] or 'unavailable'}GiB"
    )
    flags = " ".join(f"{key}={value}" for key, value in report["restricted_features"].items())
    print(f"restricted_features: {flags}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=["core"], default="core")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    report = collect_report(target=args.target, host=args.host, port=args.port)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
