#!/usr/bin/env python3
"""Run the standalone OTLP/HTTP Span Writer service.

Usage:
    python scripts/span_writer.py [--env-file infra/.env] [--host 127.0.0.1] [--port 4319]

The service uses the dedicated SPAN_WRITER_DB_USER/cm_span_writer role and a
small bounded pool/queue; it never uses cm_app or the business engine.
Passwords and connection strings are never printed.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from contextlib import suppress
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))


def _load_env(env_file: Path | None) -> None:
    if env_file is None:
        return
    if not env_file.exists():
        raise FileNotFoundError(f"env file not found: {env_file}")
    from dotenv import dotenv_values

    for key, value in dotenv_values(env_file).items():
        if value is not None and key not in os.environ:
            os.environ[key] = value


def _serve(host: str, port: int) -> None:
    import uvicorn

    from app.core.config import Settings
    from app.observability import create_span_writer_app

    settings = Settings(span_writer_host=host, span_writer_port=port)
    app = create_span_writer_app(settings)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        access_log=False,
    )
    config.load()
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        import selectors

        loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
        try:
            loop.run_until_complete(server.serve())
        finally:
            loop.close()
    else:
        asyncio.run(server.serve())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    try:
        _load_env(args.env_file)
        from app.core.config import Settings

        settings = Settings()
        host = args.host or settings.span_writer_host
        port = args.port or settings.span_writer_port
        if not (1 <= port <= 65535):
            raise ValueError("port must be between 1 and 65535")
        print(
            f"span-writer listening on http://{host}:{port} "
            f"db_role={settings.span_writer_db_user} "
            f"pool_max={settings.span_writer_pool_max_size} "
            f"queue_max={settings.span_writer_queue_size}",
            flush=True,
        )
        _serve(host, port)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001 - sanitized CLI failure
        print(f"span-writer failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
