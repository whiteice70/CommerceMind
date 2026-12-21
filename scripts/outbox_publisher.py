#!/usr/bin/env python3
"""Run the standalone transactional Outbox -> Kafka publisher.

Usage:
    python scripts/outbox_publisher.py [--env-file infra/.env] [--once]

Uses the dedicated OUTBOX_DB_USER/cm_outbox_publisher role (bounded pool) and
the configured Kafka brokers. Committed outbox rows are claimed with a lease
and only marked published after the broker acknowledges delivery; failures
retain rows for retry. Secrets, connection strings and event payloads are never
printed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import selectors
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


def _run_async(coro):
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()
    return asyncio.run(coro)


async def _serve(
    *,
    once: bool,
    max_batches: int | None,
    owner_id: str | None,
) -> int:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import Settings
    from app.infrastructure import KafkaProducerAdapter, OutboxPublisher

    settings = Settings()
    engine = create_async_engine(
        settings.outbox_sqlalchemy_url(),
        pool_size=settings.outbox_pool_max_size,
        max_overflow=0,
        pool_timeout=settings.outbox_connect_timeout_sec,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    producer = KafkaProducerAdapter.from_settings(settings)
    publisher = OutboxPublisher(
        session_factory,
        producer,
        owner_id=owner_id,
        batch_size=settings.outbox_batch_size,
        lease_seconds=settings.outbox_lease_seconds,
    )
    print(
        f"outbox-publisher starting db_role={settings.outbox_db_user} "
        f"batch_size={settings.outbox_batch_size} "
        f"lease_sec={settings.outbox_lease_seconds} "
        f"owner={publisher.owner_id}",
        flush=True,
    )
    await producer.start()
    batches = 0
    try:
        while True:
            result = await publisher.run_once()
            batches += 1
            print(
                "outbox-publisher result "
                + json.dumps(result.as_dict(), sort_keys=True),
                flush=True,
            )
            if once or (max_batches is not None and batches >= max_batches):
                return 0 if result.failed == 0 else 1
            if result.failed:
                await asyncio.sleep(settings.outbox_retry_interval_sec)
            elif result.claimed == 0:
                await asyncio.sleep(settings.outbox_poll_interval_sec)
    finally:
        try:
            await producer.stop()
        finally:
            await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=None)
    parser.add_argument(
        "--once",
        action="store_true",
        help="publish at most one batch and exit (non-zero if delivery failed)",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
        help="stop after this many batches (must be >= 1)",
    )
    parser.add_argument("--owner-id", default=None)
    args = parser.parse_args(argv)
    if args.max_batches is not None and args.max_batches < 1:
        print("ERROR: --max-batches must be >= 1", file=sys.stderr)
        return 2
    try:
        _load_env(args.env_file)
        if args.owner_id is not None and not 1 <= len(args.owner_id) <= 128:
            raise ValueError("owner-id must be 1..128 characters")
        return _run_async(
            _serve(
                once=args.once,
                max_batches=args.max_batches,
                owner_id=args.owner_id,
            )
        )
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # noqa: BLE001 - sanitized CLI failure
        print(f"outbox-publisher failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
