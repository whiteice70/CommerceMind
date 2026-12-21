#!/usr/bin/env python3
"""Query persisted business spans through the dedicated Span Writer role.

Usage:
    python scripts/query_spans.py --trace-id <32hex> [--env-file infra/.env]
    python scripts/query_spans.py --limit 20 [--env-file infra/.env]

Read-only SELECT on observe.spans via SPAN_WRITER_DB_USER; credentials are
never printed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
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


async def _query(args) -> dict:
    from app.core.config import Settings
    from app.observability import SpanStore, create_span_writer_pool

    settings = Settings(
        span_writer_db_host=args.host or Settings().span_writer_db_host,
        span_writer_db_port=args.port or Settings().span_writer_db_port,
    )
    pool = create_span_writer_pool(settings)
    await pool.open(wait=True, timeout=float(settings.span_writer_pool_timeout_sec))
    try:
        store = SpanStore(pool)
        if args.trace_id:
            spans = await store.get_trace(args.trace_id)
            return {"trace_id": args.trace_id.lower(), "count": len(spans), "spans": spans}
        spans = await store.list_recent(args.limit)
        return {"count": len(spans), "spans": spans}
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument("--trace-id", default=None)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    if args.trace_id is not None and not (
        len(args.trace_id) == 32
        and all(ch in "0123456789abcdefABCDEF" for ch in args.trace_id)
    ):
        print("trace-id must be 32 hex characters", file=sys.stderr)
        return 2
    if not (1 <= args.limit <= 500):
        print("limit must be between 1 and 500", file=sys.stderr)
        return 2
    try:
        _load_env(args.env_file)
        if sys.platform == "win32":
            previous = asyncio.get_event_loop_policy()
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
            try:
                result = asyncio.run(_query(args))
            finally:
                asyncio.set_event_loop_policy(previous)
        else:
            result = asyncio.run(_query(args))
    except Exception as exc:  # noqa: BLE001 - sanitized CLI failure
        print(f"query failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
