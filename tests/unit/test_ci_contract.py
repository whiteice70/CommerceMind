from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
OTEL_CONFIG = ROOT / "infra" / "config" / "otel" / "config.yaml"


def test_ci_workflow_runs_backend_unit_and_frontend_checks():
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    triggers = workflow.get("on", workflow.get(True))
    assert set(triggers) == {"push", "pull_request"}
    assert "permissions" in workflow
    jobs = workflow["jobs"]
    assert set(jobs) == {"backend-unit", "frontend"}
    backend_steps = jobs["backend-unit"]["steps"]
    frontend_steps = jobs["frontend"]["steps"]
    backend_runs = "\n".join(str(step.get("run", "")) for step in backend_steps)
    frontend_runs = "\n".join(str(step.get("run", "")) for step in frontend_steps)
    assert 'python-version: "3.12"' in str(backend_steps) or "3.12" in str(backend_steps)
    assert "backend/requirements.lock" in backend_runs
    assert "pytest tests/unit" in backend_runs
    assert "node-version: \"22\"" in str(frontend_steps) or "22" in str(frontend_steps)
    assert "pnpm install --frozen-lockfile" in frontend_runs
    for expected in (
        "typecheck",
        "test",
        "build",
    ):
        assert expected in frontend_runs
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "continue-on-error" not in text
    assert "secrets." not in text


def test_otel_collector_routes_traces_to_bounded_span_writer_exporter():
    config = yaml.safe_load(OTEL_CONFIG.read_text(encoding="utf-8"))
    exporters = config["exporters"]
    exporter = exporters["otlphttp/span_writer"]
    assert "${env:SPAN_WRITER_OTLP_ENDPOINT}" in exporter["endpoint"]
    assert exporter["sending_queue"]["enabled"] is True
    assert 1 <= int(exporter["sending_queue"]["queue_size"]) <= 1024
    assert exporter["retry_on_failure"]["enabled"] is True
    assert int(str(exporter["retry_on_failure"]["max_elapsed_time"]).rstrip("s")) <= 60
    pipeline = config["service"]["pipelines"]["traces"]
    assert "otlp" in pipeline["receivers"]
    assert "otlphttp/span_writer" in pipeline["exporters"]
    assert "debug" not in exporters  # debug exporter logs full span payloads
