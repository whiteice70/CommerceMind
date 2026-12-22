"""Celery application for durable index jobs (Redis DB 2, isolated broker)."""
from __future__ import annotations

import asyncio
import os
import sys

from celery import Celery
from celery.signals import worker_process_init

from app.core.config import Settings
from app.workers.jobs import run_job_id

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def create_celery(settings: Settings) -> Celery:
    app = Celery(
        "commercemind",
        broker=settings.celery_broker_url.get_secret_value(),
        backend=settings.celery_result_backend,
    )
    app.conf.update(
        task_default_queue="commercemind.jobs",
        task_always_eager=settings.celery_task_always_eager,
        task_ignore_result=True,
        broker_connection_retry_on_startup=True,
        worker_prefetch_multiplier=1,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        timezone="UTC",
        beat_schedule={
            "recover-due-jobs-every-second": {
                "task": "commercemind.scan_jobs",
                "schedule": 1.0,
            }
        },
    )

    @app.task(name="commercemind.run_job", bind=True, max_retries=0)
    def run_job(self, job_id: int):  # type: ignore[no-untyped-def]
        settings = Settings()
        async def _bounded():
            return await asyncio.wait_for(run_job_id(settings, int(job_id)), timeout=15)
        return asyncio.run(_bounded())

    @app.task(name="commercemind.scan_jobs")
    def scan_jobs() -> dict:
        settings = Settings()
        ids = asyncio.run(_scan(settings))
        for job_id in ids:
            app.send_task("commercemind.run_job", args=[job_id])
        return {"dispatched": len(ids)}

    return app


async def _scan(settings: Settings) -> list[int]:
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from app.workers.jobs import scan_jobs

    engine = create_async_engine(
        settings.job_runner_sqlalchemy_url(), pool_size=1, max_overflow=0
    )
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        return await scan_jobs(factory)
    finally:
        await engine.dispose()


settings = Settings()
celery_app = create_celery(settings)
