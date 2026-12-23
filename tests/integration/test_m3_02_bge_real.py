from __future__ import annotations

import math
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from app.core.config import Settings
from app.rag import (
    EMBED_DIM,
    RemoteEmbeddingClient,
    validate_vector,
)

ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = ROOT / "embedding" / "bge-m3"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb)


def test_real_bge_m3_gpu_service_1024_query_batch_and_metrics():
    assert MODEL_PATH.is_dir(), "local BGE-M3 model directory is required"
    port = _free_port()
    log_path = Path(tempfile.mkstemp(prefix="cm-bge-", suffix=".log")[1])
    env = os.environ.copy()
    env.update({
        "EMBED_PORT": str(port), "EMBED_HOST": "127.0.0.1",
        "EMBED_MODEL_PATH": str(MODEL_PATH), "EMBED_MODEL": "BAAI/bge-m3",
        "EMBED_DEVICE": "cuda", "EMBED_FP16": "1",
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
        "PYTHONUNBUFFERED": "1",
    })
    for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
        env.pop(key, None)
    log_file = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(
        [os.environ.get("CM_MODEL_PYTHON", sys.executable), str(ROOT / "model-service" / "server.py")],
        cwd=str(ROOT), env=env, stdout=log_file, stderr=subprocess.STDOUT,
    )
    client = RemoteEmbeddingClient(f"http://127.0.0.1:{port}", timeout_sec=10.0, batch_size=8)
    try:
        deadline = time.time() + 180
        health = None
        last_error = None
        sync = httpx.Client(trust_env=False, timeout=2.0)
        try:
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    resp = sync.get(f"http://127.0.0.1:{port}/health")
                    if resp.status_code == 200:
                        health = resp.json()
                        if health.get("status") == "ok" and health.get("loaded"):
                            break
                except httpx.HTTPError as exc:
                    last_error = type(exc).__name__
                time.sleep(0.5)
        finally:
            sync.close()
        log_file.flush()
        assert health and health.get("loaded"), (
            f"model service failed to start rc={proc.poll()} err={last_error}: "
            f"{log_path.read_text(encoding='utf-8', errors='replace')[-2000:]}"
        )
        assert health["model"] == "BAAI/bge-m3"
        assert health["dim"] == EMBED_DIM == 1024
        assert health["cuda"] is True, "GPU inference is required for M3-02"
        assert health["fp16"] is True
        assert "RTX" in health["device_name"] or "NVIDIA" in health["device_name"]

        async def call_service():
            try:
                # Online single query.
                q = await client.embed(["想买一台 6000 元以内写 Python 的轻薄笔记本"], batch_size=1)
                assert q.dim == 1024 and len(q.vectors) == 1
                validate_vector(q.vectors[0], dim=1024)
                norm = math.sqrt(sum(x * x for x in q.vectors[0]))
                assert abs(norm - 1.0) < 1e-3
                assert q.device == "cuda" and q.metrics["cuda"] is True
                # Offline batch of 8.
                texts = [
                    "ThinkPad X1 Carbon 14英寸 商务本 16GB",
                    "游戏本 RTX 4060 高刷新率电竞电脑",
                    "适合编程和数据分析的轻薄笔记本",
                    "学生上课用的长续航笔记本",
                    "设计师用的高色域屏幕笔记本",
                    "台式机 32GB 内存 编程主机",
                    "鼠标 无线静音办公鼠标",
                    "机械键盘 87键 热插拔",
                ]
                batch = await client.embed(texts, batch_size=8)
                assert len(batch.vectors) == 8
                assert all(len(v) == 1024 for v in batch.vectors)
                for vec in batch.vectors:
                    n = math.sqrt(sum(x * x for x in vec))
                    assert abs(n - 1.0) < 1e-3, n
                assert _cosine(batch.vectors[0], batch.vectors[0]) > 0.9999
                # Query/passage similarity is real semantic output, not fixture.
                sim_same = _cosine(q.vectors[0], batch.vectors[2])
                sim_mouse = _cosine(q.vectors[0], batch.vectors[6])
                assert sim_same > sim_mouse, (sim_same, sim_mouse)
                metrics_response = await client._client.get("/metrics")
                metrics = metrics_response.json()
                assert metrics["cuda"] is True and metrics["fp16"] is True
                assert metrics["max_memory_allocated_mb"] > 0
                assert metrics["memory_total_mb"] > 0
                assert metrics["max_batch_size"] == 8 and metrics["max_input_tokens"] == 512
                print(
                    "BGE_M3_GPU_METRICS",
                    f"device={metrics['device_name']}",
                    f"torch={metrics['torch_version']}",
                    f"load_ms={metrics['load_ms']}",
                    f"query_ms={q.elapsed_ms}",
                    f"batch8_ms={batch.elapsed_ms}",
                    f"max_allocated_mb={metrics['max_memory_allocated_mb']}",
                    f"max_reserved_mb={metrics['max_memory_reserved_mb']}",
                    f"total_mb={metrics['memory_total_mb']}",
                    f"sim_same={sim_same:.4f}",
                    f"sim_mouse={sim_mouse:.4f}",
                )
            finally:
                await client.aclose()
        import asyncio
        asyncio.run(call_service())
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_file.close()
        try:
            log_path.unlink()
        except OSError:
            pass
