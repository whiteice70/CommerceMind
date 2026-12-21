"""Tenant/user-scoped lookup of committed product display batches."""
from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.commerce.catalog import (
    CatalogAccessDeniedError,
    CatalogError,
)
from app.iam.tenant import TenantContext, apply_tenant_context


class BatchReferenceNotFoundError(CatalogError):
    code = "BATCH_REFERENCE_NOT_FOUND"
    http_status = 404


@dataclass(frozen=True)
class ReferencedBatch:
    id: UUID
    conversation_id: UUID
    run_id: UUID
    message_id: UUID
    message_seq: int
    goal_id: UUID | None
    items: tuple[dict[str, Any], ...]
    degraded: bool
    created_at: datetime


class ProductBatchService:
    """Read committed ``agent.product_batches`` rows for the current owner.

    Only committed batches are visible; uncommitted planned batches live only
    in checkpoints and can never be referenced. Cross-tenant/other-user lookups
    return the same not-found error without leaking existence.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    @staticmethod
    def _require_actor(context: TenantContext) -> tuple[UUID, UUID]:
        if not isinstance(context, TenantContext):
            raise CatalogAccessDeniedError(
                "tenant context is required", code="USER_CONTEXT_REQUIRED"
            )
        if not isinstance(context.tenant_id, UUID):
            raise CatalogAccessDeniedError(
                "tenant context is invalid", code="USER_CONTEXT_REQUIRED"
            )
        if context.user_id is None or not isinstance(context.user_id, UUID):
            raise CatalogAccessDeniedError(
                "user context is required", code="USER_CONTEXT_REQUIRED"
            )
        return context.tenant_id, context.user_id

    @asynccontextmanager
    async def _tenant_tx(self, context: TenantContext):
        async with self._session_factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                yield session

    async def _require_membership(
        self, session: AsyncSession, tenant_id: UUID, user_id: UUID
    ) -> None:
        row = (
            await session.execute(
                text(
                    "SELECT 1 FROM iam.memberships m "
                    "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                    "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                    "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                ),
                {"tenant_id": tenant_id, "user_id": user_id},
            )
        ).first()
        if row is None:
            raise CatalogAccessDeniedError(
                "active membership is required for this tenant"
            )

    async def get_referenced_batch(
        self,
        context: TenantContext,
        batch_id: UUID | str,
        *,
        conversation_id: UUID | str | None = None,
    ) -> ReferencedBatch:
        tenant_id, user_id = self._require_actor(context)
        try:
            parsed_batch = UUID(str(batch_id))
        except (ValueError, AttributeError, TypeError):
            raise BatchReferenceNotFoundError("product batch was not found") from None
        parsed_conversation: UUID | None = None
        if conversation_id is not None:
            try:
                parsed_conversation = UUID(str(conversation_id))
            except (ValueError, AttributeError, TypeError):
                raise BatchReferenceNotFoundError(
                    "product batch was not found"
                ) from None

        filters = [
            "pb.id = :batch_id",
            "pb.tenant_id = :tenant_id",
            "c.user_id = :user_id",
        ]
        params: dict[str, Any] = {
            "batch_id": parsed_batch,
            "tenant_id": tenant_id,
            "user_id": user_id,
        }
        if parsed_conversation is not None:
            filters.append("pb.conversation_id = :conversation_id")
            params["conversation_id"] = parsed_conversation
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    text(
                        "SELECT pb.id, pb.conversation_id, pb.run_id, pb.message_id, "
                        "pb.message_seq, pb.goal_id, pb.items, pb.degraded, pb.created_at "
                        "FROM agent.product_batches pb "
                        "JOIN agent.conversations c "
                        "ON c.id = pb.conversation_id AND c.tenant_id = pb.tenant_id "
                        "WHERE " + " AND ".join(filters)
                    ),
                    params,
                )
            ).mappings().first()
        if row is None:
            raise BatchReferenceNotFoundError("product batch was not found")
        raw_items = row["items"]
        if isinstance(raw_items, str):
            raw_items = json.loads(raw_items)
        if not isinstance(raw_items, list) or any(
            not isinstance(item, Mapping) for item in raw_items
        ):
            raise BatchReferenceNotFoundError("product batch was not found")
        return ReferencedBatch(
            id=row["id"],
            conversation_id=row["conversation_id"],
            run_id=row["run_id"],
            message_id=row["message_id"],
            message_seq=int(row["message_seq"]),
            goal_id=row["goal_id"],
            items=tuple(dict(item) for item in raw_items),
            degraded=bool(row["degraded"]),
            created_at=row["created_at"],
        )
