#!/usr/bin/env python3
"""Run the independent LangGraph checkpoint schema migration.

Usage:
    python scripts/migrate_checkpoint.py --env-file infra/.env

The script reads CHECKPOINT_* configuration, runs ``await saver.setup()`` as
the configured migration role against the isolated checkpoint database, and
grants the runtime role DML-only privileges. It never prints passwords or DSNs.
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

from app.agent.checkpoint_migration import migrate_checkpoint  # noqa: E402
from app.core.config import Settings  # noqa: E402


def _load_checkpoint_env(env_file: Path) -> None:
    from dotenv import dotenv_values

    for key, value in dotenv_values(env_file).items():
        if key.startswith("CHECKPOINT_") and value is not None and key not in os.environ:
            os.environ[key] = value


def _build_settings(env_file: Path | None) -> Settings:
    if env_file is not None:
        if not env_file.exists():
            raise FileNotFoundError(f"env file not found: {env_file}")
        _load_checkpoint_env(env_file)
    return Settings()


async def _run(env_file: Path | None) -> dict:
    settings = _build_settings(env_file)
    result = await migrate_checkpoint(settings)
    return result.to_dict()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="optional env file from which CHECKPOINT_* values are read if unset",
    )
    args = parser.parse_args(argv)

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    try:
        summary = asyncio.run(_run(args.env_file))
    except Exception as exc:  # noqa: BLE001 - sanitized CLI failure
        from pydantic import ValidationError

        if isinstance(exc, ValidationError):
            messages = "; ".join(str(err.get("msg", "invalid configuration")) for err in exc.errors())
            print(f"checkpoint migration failed: invalid configuration: {messages}", file=sys.stderr)
        else:
            print(
                f"checkpoint migration failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
