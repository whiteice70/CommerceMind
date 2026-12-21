from __future__ import annotations

import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCTOR = ROOT / "scripts" / "doctor.py"


def _load_doctor_module():
    spec = importlib.util.spec_from_file_location("cm_doctor_under_test", DOCTOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_doctor(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(DOCTOR), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_doctor_core_reports_required_checks_as_json():
    completed = _run_doctor("--target", "core", "--port", str(_free_port()), "--json")
    assert completed.returncode == 0, completed.stderr
    data = json.loads(completed.stdout)
    assert data["target"] == "core"
    assert data["ok"] is True
    checks = {item["name"]: item for item in data["checks"]}
    assert {"python_version", "required_modules", "required_files", "port"}.issubset(checks)
    assert all(item["ok"] for item in checks.values())
    assert data["environment"]["project_root"] == str(ROOT)
    assert "disk_free_gib" in data["resources"]
    assert "docker" in data["resources"]
    assert {"MODEL_MODE", "ALLOW_PAID_LLM", "ENABLE_RERANK", "ENABLE_LONG_MEMORY"} <= set(
        data["restricted_features"]
    )


def test_doctor_detects_port_conflict():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        completed = _run_doctor("--target", "core", "--port", str(port), "--json")

    assert completed.returncode == 1
    data = json.loads(completed.stdout)
    assert data["ok"] is False
    port_check = next(item for item in data["checks"] if item["name"] == "port")
    assert port_check["ok"] is False
    assert "in use" in port_check["detail"]


def test_doctor_unknown_target_returns_nonzero():
    completed = _run_doctor("--target", "not-a-real-target")
    assert completed.returncode != 0


def test_doctor_missing_required_module_marks_report_not_ok():
    doctor = _load_doctor_module()
    report = doctor.collect_report(
        target="core",
        port=_free_port(),
        required_modules=["cm_module_that_does_not_exist_9d2f"],
    )
    assert report["ok"] is False
    module_check = next(item for item in report["checks"] if item["name"] == "required_modules")
    assert module_check["ok"] is False
    assert "cm_module_that_does_not_exist_9d2f" in module_check["detail"]


def test_doctor_rejects_python_below_312():
    doctor = _load_doctor_module()
    ok, detail = doctor.check_python_version((3, 11, 18))
    assert ok is False
    assert "3.11.18" in detail
