#!/usr/bin/env python3
"""Task verification entry point for CommerceMind V2.6.1.

Runs the task's configured real test command, rejects zero-test collection,
failing subprocesses and skipped required tests, and writes redacted evidence
under .harness/runs/<run_id>/.

Exit codes: 0 = passed, 1 = assertion/test failure, 2 = missing mapping/args.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS_DIR = ROOT / ".harness" / "runs"

TASK_SPECS: dict[str, dict] = {
    "M0-01": {
        "title": "FastAPI 工厂、live、doctor 与 verify",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
        ],
        "min_tests": 10,
        "mode": "unit",
        "boundaries": [
            "真实执行 pytest 单元测试：应用工厂、/health/live、doctor 行为与 verify 合同",
            "未连接真实数据库、Redis、Kafka、LLM、浏览器或 GPU；这些由后续任务验收",
        ],
    },
    "M0-02": {
        "title": "异步数据库、迁移、测试栈隔离",
        "tests": [
            "tests/unit/test_health.py",
            "tests/unit/test_doctor.py",
            "tests/unit/test_verify_contract.py",
            "tests/unit/test_db_config.py",
            "tests/unit/test_readiness.py",
            "tests/integration/test_m0_02_database.py",
        ],
        "min_tests": 18,
        "mode": "unit+integration",
        "env": {"CMH_TEST_STACK": "1"},
        "boundaries": [
            "真实执行：pytest 单元测试 + 隔离 cmh_local PostgreSQL 测试栈（127.0.0.1:15432）空库 Alembic 升 head 与 ready 探针",
            "断库检查使用不可达本地端口模拟连接失败；未验证 Redis/Kafka/模型/浏览器",
        ],
    },
}


def parse_junit(path: Path) -> dict:
    counts = {
        "report_present": False,
        "tests": 0,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
    }
    if not path.exists():
        return counts
    try:
        root = ET.parse(path).getroot()
    except (ET.ParseError, OSError):
        return counts
    if root.tag == "testsuite":
        suites = [root]
    else:
        suites = list(root.findall("testsuite"))
        if not suites:
            suites = list(root.iter("testsuite"))
    for suite in suites:
        counts["tests"] += int(suite.get("tests", 0) or 0)
        counts["failures"] += int(suite.get("failures", 0) or 0)
        counts["errors"] += int(suite.get("errors", 0) or 0)
        counts["skipped"] += int(suite.get("skipped", 0) or 0)
    counts["report_present"] = True
    return counts


def evaluate_pytest_result(
    exit_code: int | None, counts: dict, min_tests: int = 1
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    if counts.get("report_present", True) is False:
        reasons.append("junit report missing")
    tests = int(counts.get("tests", 0) or 0)
    failures = int(counts.get("failures", 0) or 0)
    errors = int(counts.get("errors", 0) or 0)
    skipped = int(counts.get("skipped", 0) or 0)
    passed = tests - failures - errors - skipped
    if exit_code != 0:
        reasons.append(f"pytest exited {exit_code}")
    if tests == 0:
        reasons.append("zero tests collected")
    elif tests < int(min_tests):
        reasons.append(f"collected {tests} tests, below required {min_tests}")
    if failures > 0:
        reasons.append(f"{failures} test(s) failed")
    if errors > 0:
        reasons.append(f"{errors} test error(s)")
    if skipped > 0:
        reasons.append(f"{skipped} required test(s) skipped")
    if tests > 0 and passed <= 0 and not reasons:
        reasons.append("no passing tests")
    return (len(reasons) == 0, reasons)


def run_pytest(
    test_paths: list[str],
    run_dir: Path | None = None,
    python_executable: str | None = None,
    min_tests: int = 1,
    timeout_seconds: int = 300,
    extra_env: dict[str, str] | None = None,
) -> dict:
    if run_dir is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = RUNS_DIR / f"{stamp}-adhoc"
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    junit = run_dir / "junit.xml"
    if junit.exists():
        junit.unlink()

    python_exe = python_executable or sys.executable
    command = [python_exe, "-m", "pytest", *list(test_paths), "-q", f"--junitxml={junit}"]
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    started = time.monotonic()
    timed_out = False
    exit_code: int | None = None
    output = ""

    try:
        completed = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env=env,
        )
        exit_code = completed.returncode
        output = (completed.stdout or "") + (completed.stderr or "")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", "replace")
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", "replace")
        output = stdout + stderr
    except OSError as exc:
        output = f"failed to launch pytest: {exc}"

    duration = round(time.monotonic() - started, 3)
    output_file = run_dir / "pytest-output.txt"
    output_file.write_text(output, encoding="utf-8")

    commands_log = run_dir / "commands.log"
    with commands_log.open("a", encoding="utf-8") as handle:
        handle.write(
            f"{datetime.now(timezone.utc).isoformat()} exit_code={exit_code} "
            f"cwd={ROOT} cmd={' '.join(command)}\n"
        )

    counts = parse_junit(junit)
    if timed_out:
        passed = False
        reasons = [f"pytest timed out after {timeout_seconds}s"]
    elif exit_code is None:
        passed = False
        reasons = ["pytest could not start"]
    else:
        passed, reasons = evaluate_pytest_result(exit_code, counts, min_tests=min_tests)

    return {
        "passed": passed,
        "exit_code": exit_code,
        "counts": counts,
        "reasons": reasons,
        "timed_out": timed_out,
        "duration_sec": duration,
        "command": command,
        "junit": str(junit),
        "output_file": str(output_file),
        "run_dir": str(run_dir),
    }


def _write_evidence(task_id: str, spec: dict, run_id: str, run_dir: Path, result: dict) -> dict:
    counts = result["counts"]
    tests = int(counts.get("tests", 0) or 0)
    failures = int(counts.get("failures", 0) or 0)
    errors = int(counts.get("errors", 0) or 0)
    skipped = int(counts.get("skipped", 0) or 0)
    passed_count = max(tests - failures - errors - skipped, 0)
    status = "passed" if result["passed"] else "failed"
    now = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    report = {
        "schema": 1,
        "design": "2.6.1",
        "task_id": task_id,
        "title": spec["title"],
        "run_id": run_id,
        "status": status,
        "mode": spec["mode"],
        "timestamp": now,
        "command": " ".join(result["command"]),
        "exit_code": result["exit_code"],
        "counts": {
            "tests": tests,
            "passed": passed_count,
            "failed": failures,
            "errors": errors,
            "skipped": skipped,
        },
        "reasons": result["reasons"],
        "duration_sec": result["duration_sec"],
        "boundaries": spec["boundaries"],
        "evidence": {
            "report_md": str((run_dir / "report.md").relative_to(ROOT)).replace("\\", "/"),
            "report_json": str((run_dir / "report.json").relative_to(ROOT)).replace("\\", "/"),
            "junit": str(Path(result["junit"]).relative_to(ROOT)).replace("\\", "/")
            if Path(result["junit"]).exists()
            else None,
            "pytest_output": str(Path(result["output_file"]).relative_to(ROOT)).replace("\\", "/"),
            "commands_log": str((run_dir / "commands.log").relative_to(ROOT)).replace("\\", "/"),
        },
    }
    (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        f"# 验收证据：{task_id}",
        "",
        f"- 状态：{status}",
        f"- 任务：{spec['title']}",
        f"- 时间：{now}",
        f"- 模式：{spec['mode']}（真实执行 pytest 子进程）",
        f"- 命令：`{' '.join(result['command'])}`",
        f"- 退出码：{result['exit_code']}",
        f"- 计数：tests={tests}, passed={passed_count}, failed={failures}, errors={errors}, skipped={skipped}, duration={result['duration_sec']}s",
        "",
        "## 失败/未通过原因",
        "",
    ]
    if result["reasons"]:
        lines.extend(f"- {reason}" for reason in result["reasons"])
    else:
        lines.append("- 无")
    lines.extend(["", "## 证据文件", ""])
    for label, rel in report["evidence"].items():
        lines.append(f"- {label}: `{rel}`")
    lines.extend(["", "## 范围边界", ""])
    lines.extend(f"- {item}" for item in spec["boundaries"])
    lines.append("")
    (run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--task")
    group.add_argument("--fault")
    group.add_argument("--stage")
    parser.add_argument("--run-id")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)

    if args.task is None:
        label = f"--fault {args.fault}" if args.fault else f"--stage {args.stage}"
        print(f"ERROR: no verification mapping for {label} in current baseline", file=sys.stderr)
        return 2

    spec = TASK_SPECS.get(args.task)
    if spec is None:
        print(f"ERROR: no verification mapping for task {args.task}", file=sys.stderr)
        return 2

    run_id = args.run_id or (
        datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + args.task.lower()
    )
    if not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        print("ERROR: run-id must contain only letters, digits, dot, underscore or dash", file=sys.stderr)
        return 2
    run_dir = RUNS_DIR / run_id

    result = run_pytest(
        spec["tests"],
        run_dir=run_dir,
        min_tests=spec["min_tests"],
        extra_env=spec.get("env"),
    )
    report = _write_evidence(args.task, spec, run_id, run_dir, result)

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mark = "PASS" if result["passed"] else "FAIL"
        counts = report["counts"]
        print(
            f"[{mark}] {args.task} {spec['title']} - "
            f"tests={counts['tests']} passed={counts['passed']} failed={counts['failed']} "
            f"errors={counts['errors']} skipped={counts['skipped']}"
        )
        if result["reasons"]:
            print("reasons: " + "; ".join(result["reasons"]))
        print(f"report: {report['evidence']['report_md']}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
