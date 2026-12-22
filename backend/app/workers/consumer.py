"""Kafka events -> Inbox + durable jobs -> Celery dispatch.

The Kafka consumer commits offsets only after the Inbox/jobs transaction
commits. Dispatch happens after commit; if the broker is unavailable, jobs
remain durably pending and Beat/recovery re-dispatches them.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.iam.tenant import TenantContext, apply_tenant_context
from app.workers.jobs import accept_event_to_inbox_and_jobs


class EventInboxService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        dispatch: Callable[[int], Any] | None = None,
    ) -> None:
        self._factory = session_factory
        self._dispatch = dispatch

    async def handle(self, event: Mapping[str, Any]) -> dict[str, Any]:
        from uuid import UUID

        context = TenantContext(tenant_id=UUID(str(event["tenant_id"])), user_id=None, request_id="kafka-consumer")
        async with self._factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                result = await accept_event_to_inbox_and_jobs(
                    session, consumer_group=str(event.get("consumer_group", "cm.product-index")), event=event
                )
        # Dispatch only after successful commit so broker loss cannot drop jobs.
        dispatch_errors = 0
        if self._dispatch is not None:
            for job_id in result["job_ids"]:
                try:
                    self._dispatch(job_id)
                except Exception:  # broker loss must not lose committed jobs
                    dispatch_errors += 1
        return {**result, "dispatch_errors": dispatch_errors}


def make_celery_dispatch(app: Any) -> Callable[[int], Any]:
    def dispatch(job_id: int) -> Any:
        return app.send_task("commercemind.run_job", args=[job_id])
    return dispatch
