from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TEST_ENV_FILE = ROOT / "infra" / ".env.test"


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if match:
            values[match.group(1)] = match.group(2)
    return values


def run_teststack(action: str, timeout: int = 240, extra_args: list[str] | None = None) -> None:
    completed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "teststack.py"), action, *(extra_args or [])],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            f"teststack {action} failed rc={completed.returncode}: "
            f"{(completed.stdout + completed.stderr)[-800:]}"
        )


@pytest.fixture(scope="session")
def isolated_test_env() -> dict[str, str]:
    if os.environ.get("CMH_TEST_STACK") != "1":
        pytest.skip("requires isolated cmh_local test stack (set CMH_TEST_STACK=1)")
    assert TEST_ENV_FILE.exists(), "infra/.env.test is required for the isolated test stack"
    env = read_env_file(TEST_ENV_FILE)
    assert env.get("COMPOSE_PROJECT_NAME") == "cmh_local"
    assert env.get("APP_ENV") == "test"
    assert env.get("PG_HOST") == "postgres"
    for key in ("PG_ADMIN_PASSWORD", "PG_MIGRATOR_PASSWORD", "PG_APP_PASSWORD"):
        assert env.get(key), f"{key} missing in infra/.env.test"
    flags: list[str] = []
    if os.environ.get("CMH_TEST_REDIS") == "1":
        flags.append("--with-redis")
    if os.environ.get("CMH_TEST_KAFKA") == "1":
        flags.append("--with-kafka")
    if os.environ.get("CMH_TEST_ES") == "1":
        flags.append("--with-es")
    if os.environ.get("CMH_TEST_MILVUS") == "1":
        flags.append("--with-milvus")
    if os.environ.get("CMH_TEST_GRAPH") == "1":
        flags.append("--with-graph")
    run_teststack("up", extra_args=flags)
    try:
        yield env
    finally:
        run_teststack("stop", extra_args=flags)
