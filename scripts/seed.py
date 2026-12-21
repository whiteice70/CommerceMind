#!/usr/bin/env python3
"""Seed deterministic synthetic datasets into a migrated CommerceMind database.

Usage:
    python scripts/seed.py --dataset smoke [--env-file infra/.env]

The smoke dataset adds identity samples (two stores, consumers and operators)
and the design-section-9 synthetic product catalog. Repeated imports are
idempotent and never increase row counts. Passwords and DSNs are never printed.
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

from sqlalchemy.engine import URL  # noqa: E402

from app.commerce.seed import SMOKE_PRODUCT_SPECS, seed_smoke  # noqa: E402

SUPPORTED_DATASETS = ("smoke",)


def _load_env(env_file: Path | None) -> None:
    if env_file is None:
        return
    if not env_file.exists():
        raise FileNotFoundError(f"env file not found: {env_file}")
    from dotenv import dotenv_values

    for key, value in dotenv_values(env_file).items():
        if value is not None and key not in os.environ:
            os.environ[key] = value


def _build_admin_url() -> URL:
    password = os.environ.get("PG_ADMIN_PASSWORD", "")
    if not password:
        raise RuntimeError("PG_ADMIN_PASSWORD is required for smoke seeding")
    host = os.environ.get("PG_HOST", "postgres")
    port_text = os.environ.get("PG_PORT", "5432")
    try:
        port = int(port_text)
    except ValueError:
        raise RuntimeError("PG_PORT must be an integer") from None
    database = os.environ.get("POSTGRES_DB", "commercemind")
    return URL.create(
        "postgresql+asyncpg",
        username=os.environ.get("PG_ADMIN_USER", "cm_admin"),
        password=password,
        host=host,
        port=port,
        database=database,
    )


async def _run(dataset: str, env_file: Path | None) -> dict:
    _load_env(env_file)
    if dataset not in SUPPORTED_DATASETS:
        raise ValueError(f"unsupported dataset: {dataset}")
    url = _build_admin_url()
    return await seed_smoke(url, password=os.environ.get("CM_SEED_PASSWORD") or None)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, help="dataset name (smoke)")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="optional env file read only for variables not already set",
    )
    args = parser.parse_args(argv)

    if args.dataset not in SUPPORTED_DATASETS:
        print(
            f"unsupported dataset: {args.dataset}; expected one of {', '.join(SUPPORTED_DATASETS)}",
            file=sys.stderr,
        )
        return 2

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    try:
        summary = asyncio.run(_run(args.dataset, args.env_file))
    except Exception as exc:  # noqa: BLE001 - sanitized CLI failure
        print(f"seed failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
