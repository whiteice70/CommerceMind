from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / "scripts" / "verify.py"


def _load_verify_module():
    spec = importlib.util.spec_from_file_location("cm_verify_under_test", VERIFY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _counts(*, tests: int, failures: int = 0, errors: int = 0, skipped: int = 0) -> dict:
    return {
        "report_present": True,
        "tests": tests,
        "failures": failures,
        "errors": errors,
        "skipped": skipped,
    }


def test_evaluate_rejects_zero_collected_tests():
    verify = _load_verify_module()
    passed, reasons = verify.evaluate_pytest_result(0, _counts(tests=0), min_tests=1)
    assert passed is False
    assert any("zero tests collected" in reason for reason in reasons)


def test_evaluate_rejects_failing_subprocess():
    verify = _load_verify_module()
    passed, reasons = verify.evaluate_pytest_result(1, _counts(tests=3, failures=1), min_tests=1)
    assert passed is False
    assert any("pytest exited 1" in reason for reason in reasons)
    assert any("failed" in reason for reason in reasons)


def test_evaluate_rejects_skipped_required_tests():
    verify = _load_verify_module()
    passed, reasons = verify.evaluate_pytest_result(0, _counts(tests=2, skipped=1), min_tests=1)
    assert passed is False
    assert any("skipped" in reason for reason in reasons)


def test_evaluate_rejects_fewer_than_min_tests():
    verify = _load_verify_module()
    passed, reasons = verify.evaluate_pytest_result(0, _counts(tests=2), min_tests=5)
    assert passed is False
    assert any("below required 5" in reason for reason in reasons)


def test_evaluate_accepts_clean_passing_result():
    verify = _load_verify_module()
    passed, reasons = verify.evaluate_pytest_result(0, _counts(tests=3), min_tests=1)
    assert passed is True
    assert reasons == []


def test_run_pytest_rejects_zero_collection(tmp_path):
    verify = _load_verify_module()
    empty_test = tmp_path / "test_empty.py"
    empty_test.write_text("# intentionally contains no tests\n", encoding="utf-8")

    result = verify.run_pytest([str(empty_test)], run_dir=tmp_path / "zero-run", min_tests=1)

    assert result["passed"] is False
    assert result["counts"]["tests"] == 0
    assert any("zero tests collected" in reason for reason in result["reasons"])


def test_run_pytest_rejects_failing_test(tmp_path):
    verify = _load_verify_module()
    failing_test = tmp_path / "test_failing.py"
    failing_test.write_text("def test_always_fails():\n    assert 1 == 2\n", encoding="utf-8")

    result = verify.run_pytest([str(failing_test)], run_dir=tmp_path / "fail-run", min_tests=1)

    assert result["passed"] is False
    assert result["exit_code"] not in (0, None)
    assert result["counts"]["failures"] >= 1


def test_verify_cli_unknown_task_returns_2():
    completed = subprocess.run(
        [sys.executable, str(VERIFY), "--task", "UNKNOWN-999"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 2
    assert "no verification mapping" in (completed.stdout + completed.stderr).lower()
