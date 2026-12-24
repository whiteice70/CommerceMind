"""Consistent catalog scope snapshots and per-target contiguous readiness.

Each product transaction advances the version of the catalog scopes it
affects (``all``, the new category and, when the category changes, the old
category) and records which index targets that change requires. A target is
contiguous up to version N only when every scope change up to N either did not
require that target or has a succeeded job (including a newer succeeded version
that superseded the entity). Candidate cache reads and writes are allowed only
when every required target is ready at the current scope version.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.iam.tenant import TenantContext, apply_tenant_context

JOB_TARGETS = ("search_docs", "milvus_vectors")
_CATEGORY_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")


class ReadinessUnavailable(RuntimeError):
    """A consistent scope snapshot could not be established."""


@dataclass(frozen=True)
class ScopeSnapshot:
    tenant_id: UUID
    scope: str
    catalog_version: int
    required_targets: tuple[str, ...]
    contiguous: dict[str, int]
    ready: bool

    def target_version(self, target: str) -> int:
        return int(self.contiguous.get(target, 0))

    def same_sequence(self, other: "ScopeSnapshot") -> bool:
        return (
            self.tenant_id == other.tenant_id
            and self.scope == other.scope
            and self.catalog_version == other.catalog_version
            and self.required_targets == other.required_targets
            and self.contiguous == other.contiguous
            and self.ready == other.ready
        )


def scope_for_category(category: str | None) -> str:
    if category is None:
        return "all"
    if not isinstance(category, str):
        raise ValueError("category is invalid")
    normalized = category.strip()
    if not _CATEGORY_PATTERN.fullmatch(normalized):
        raise ValueError("category is invalid")
    return f"category:{normalized}"


class ScopeVersionTracker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        targets: tuple[str, ...] = JOB_TARGETS,
    ) -> None:
        if not targets or any(t not in JOB_TARGETS for t in targets):
            raise ValueError("targets must be a subset of search_docs/milvus_vectors")
        self._factory = session_factory
        self._targets = tuple(dict.fromkeys(targets))

    @property
    def targets(self) -> tuple[str, ...]:
        return self._targets

    async def read_snapshot(
        self, context: TenantContext, category: str | None = None
    ) -> ScopeSnapshot:
        if not isinstance(context, TenantContext) or not isinstance(context.tenant_id, UUID):
            raise ReadinessUnavailable("tenant context is required")
        scope = scope_for_category(category)
        try:
            async with self._factory() as session:
                async with session.begin():
                    await session.execute(
                        text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    )
                    await apply_tenant_context(session, context)
                    current = (
                        await session.execute(
                            text(
                                "SELECT current_version FROM catalog.scope_versions "
                                "WHERE tenant_id = :tenant_id AND scope = :scope"
                            ),
                            {"tenant_id": context.tenant_id, "scope": scope},
                        )
                    ).scalar_one_or_none()
                    current_version = int(current or 0)
                    contiguous: dict[str, int] = {}
                    if current_version == 0 or not self._targets:
                        contiguous = {target: 0 for target in self._targets}
                        return ScopeSnapshot(
                            tenant_id=context.tenant_id,
                            scope=scope,
                            catalog_version=0,
                            required_targets=self._targets,
                            contiguous=contiguous,
                            ready=True,
                        )
                    for target in self._targets:
                        changes = (
                            await session.execute(
                                text(
                                    "SELECT sc.scope_version, sc.required_targets, "
                                    "EXISTS (SELECT 1 FROM workers.jobs j "
                                    " WHERE j.tenant_id = sc.tenant_id "
                                    " AND j.entity_type = 'product' "
                                    " AND j.entity_id = sc.entity_id "
                                    " AND j.target = :target "
                                    " AND j.status = 'succeeded' "
                                    " AND (j.source_version = sc.source_version "
                                    "      OR j.source_version > sc.source_version)) "
                                    "AS satisfied "
                                    "FROM catalog.scope_changes sc "
                                    "WHERE sc.tenant_id = :tenant_id "
                                    "AND sc.scope = :scope "
                                    "AND sc.scope_version <= :version "
                                    "ORDER BY sc.scope_version ASC"
                                ),
                                {
                                    "tenant_id": context.tenant_id,
                                    "scope": scope,
                                    "version": current_version,
                                    "target": target,
                                },
                            )
                        ).all()
                        progress = 0
                        for scope_version, required_targets, satisfied in changes:
                            required = tuple(required_targets or ())
                            if target not in required or bool(satisfied):
                                progress = int(scope_version)
                                continue
                            break
                        contiguous[target] = progress
        except Exception as exc:
            if isinstance(exc, ReadinessUnavailable):
                raise
            raise ReadinessUnavailable(type(exc).__name__) from None
        return ScopeSnapshot(
            tenant_id=context.tenant_id,
            scope=scope,
            catalog_version=current_version,
            required_targets=self._targets,
            contiguous=contiguous,
            ready=all(contiguous.get(target, 0) >= current_version for target in self._targets),
        )


def snapshot_to_dict(snapshot: ScopeSnapshot) -> dict[str, Any]:
    return {
        "scope": snapshot.scope,
        "catalog_version": snapshot.catalog_version,
        "required_targets": list(snapshot.required_targets),
        "contiguous": dict(snapshot.contiguous),
    }
