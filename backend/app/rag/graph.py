"""On-demand tenant-scoped Neo4j compatibility evidence (max two hops).

Only relations explicitly marked ``approved=true`` inside the caller's tenant
are accepted. Missing evidence never becomes a compatibility promise, and any
graph timeout/unavailability returns UNKNOWN with ``degraded=True``.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.iam.tenant import TenantContext

_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$")
_REL_TYPES = {"compatible": "COMPATIBLE", "incompatible": "INCOMPATIBLE"}


class GraphError(RuntimeError):
    code = "GRAPH_UNAVAILABLE"


class GraphTimeoutError(GraphError):
    code = "GRAPH_TIMEOUT"


class GraphUnavailableError(GraphError):
    code = "GRAPH_UNAVAILABLE"


@dataclass(frozen=True)
class CompatibilityOutcome:
    status: str
    evidence: tuple[str, ...]
    degraded: bool
    reason: str | None = None

    @property
    def promises_compatible(self) -> bool:
        return self.status == "compatible" and not self.degraded


def _tenant_text(context: TenantContext) -> str:
    if not isinstance(context, TenantContext) or not isinstance(context.tenant_id, UUID):
        raise GraphUnavailableError("tenant context is required")
    return str(context.tenant_id)


def _ref_text(ref: str) -> str:
    if not isinstance(ref, str) or not _REF_PATTERN.fullmatch(ref):
        raise GraphUnavailableError("graph reference is invalid")
    return ref


class Neo4jGraphStore:
    def __init__(
        self,
        *,
        uri: str,
        user: str = "neo4j",
        password: str = "",
        timeout_sec: float = 2.0,
        driver: Any | None = None,
    ) -> None:
        if timeout_sec <= 0:
            raise ValueError("Neo4j timeout must be positive")
        self._uri = uri
        self._user = user
        self._password = password
        self._timeout = timeout_sec
        self._driver = driver
        self._owns_driver = driver is None
        self.call_count = 0

    @classmethod
    def from_settings(cls, settings: Any) -> "Neo4jGraphStore":
        return cls(
            uri=settings.neo4j_uri,
            user=settings.neo4j_user,
            password=settings.neo4j_password.get_secret_value(),
            timeout_sec=settings.neo4j_timeout_sec,
        )

    def _get_driver(self) -> Any:
        if self._driver is None:
            try:
                from neo4j import AsyncGraphDatabase
            except ImportError as exc:
                raise GraphUnavailableError("neo4j driver is not installed") from None
            try:
                self._driver = AsyncGraphDatabase.driver(
                    self._uri,
                    auth=(self._user, self._password),
                    connection_timeout=self._timeout,
                )
            except Exception as exc:  # noqa: BLE001 - never leak credentials
                raise GraphUnavailableError(type(exc).__name__) from None
        return self._driver

    async def _run(self, cypher: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        driver = self._get_driver()

        async def execute() -> list[dict[str, Any]]:
            async with driver.session(database="neo4j") as session:
                result = await session.run(cypher, params)
                return await result.data()

        try:
            return await asyncio.wait_for(execute(), timeout=self._timeout)
        except asyncio.TimeoutError:
            raise GraphTimeoutError("Neo4j operation timed out") from None
        except GraphError:
            raise
        except Exception as exc:  # noqa: BLE001 - no secrets or payloads
            text = str(exc).lower()
            if "timeout" in text or "deadline" in text:
                raise GraphTimeoutError(type(exc).__name__) from None
            raise GraphUnavailableError(type(exc).__name__) from None

    async def close(self) -> None:
        if self._driver is not None and self._owns_driver:
            try:
                await asyncio.wait_for(self._driver.close(), timeout=self._timeout)
            except Exception:  # noqa: BLE001
                pass
            self._driver = None

    async def clear_tenant(self, context: TenantContext) -> None:
        """Maintenance/test cleanup for one tenant's graph nodes only."""
        tenant = _tenant_text(context)
        await self._run(
            "MATCH (n:Entity {tenant_id: $tenant_id}) DETACH DELETE n",
            {"tenant_id": tenant},
        )

    async def upsert_entity(
        self, context: TenantContext, *, ref: str, kind: str = "product"
    ) -> None:
        tenant = _tenant_text(context)
        clean_ref = _ref_text(ref)
        if kind not in {"product", "standard"}:
            raise GraphUnavailableError("entity kind is invalid")
        await self._run(
            "MERGE (n:Entity {tenant_id: $tenant_id, ref: $ref}) "
            "SET n.kind = $kind RETURN n.ref AS ref",
            {"tenant_id": tenant, "ref": clean_ref, "kind": kind},
        )

    async def upsert_relation(
        self,
        context: TenantContext,
        *,
        left_ref: str,
        right_ref: str,
        status: str,
        approved: bool,
        source: str = "manual",
    ) -> bool:
        tenant = _tenant_text(context)
        left = _ref_text(left_ref)
        right = _ref_text(right_ref)
        rel = _REL_TYPES.get(status)
        if rel is None:
            raise GraphUnavailableError("relation status is invalid")
        if not isinstance(approved, bool):
            raise GraphUnavailableError("approved must be boolean")
        clean_source = source if isinstance(source, str) and len(source) <= 64 else "manual"
        # rel is chosen from the fixed whitelist above; all values are bound.
        rows = await self._run(
            f"MATCH (a:Entity {{tenant_id: $tenant_id, ref: $left}}), "
            f"(b:Entity {{tenant_id: $tenant_id, ref: $right}}) "
            f"MERGE (a)-[r:{rel}]->(b) "
            "SET r.tenant_id = $tenant_id, r.approved = $approved, r.source = $source "
            "RETURN type(r) AS rel",
            {
                "tenant_id": tenant, "left": left, "right": right,
                "approved": approved, "source": clean_source,
            },
        )
        return bool(rows)

    async def check_compatibility(
        self, context: TenantContext, left_ref: str, right_ref: str
    ) -> CompatibilityOutcome:
        self.call_count += 1
        try:
            tenant = _tenant_text(context)
            left = _ref_text(left_ref)
            right = _ref_text(right_ref)
        except GraphUnavailableError:
            return CompatibilityOutcome("unknown", (), False, "invalid_reference")
        try:
            rows = await self._run(
                "MATCH p=(a:Entity {tenant_id: $tenant_id, ref: $left})"
                "-[rels*1..2]-(b:Entity {tenant_id: $tenant_id, ref: $right}) "
                "WHERE ALL(r IN rels WHERE r.tenant_id = $tenant_id AND r.approved = true) "
                "RETURN [r IN rels | type(r)] AS kinds, "
                "[n IN nodes(p) | n.ref] AS refs LIMIT 10",
                {"tenant_id": tenant, "left": left, "right": right},
            )
        except GraphTimeoutError:
            return CompatibilityOutcome("unknown", (), True, "graph_timeout")
        except GraphUnavailableError:
            return CompatibilityOutcome("unknown", (), True, "graph_unavailable")
        evidence: list[str] = []
        has_compatible = False
        has_incompatible = False
        for row in rows or []:
            kinds = row.get("kinds") or []
            refs = row.get("refs") or []
            if not isinstance(kinds, list) or not isinstance(refs, list):
                continue
            text = " - ".join(
                f"{refs[i] if i < len(refs) else '?'} -[{kinds[i]}]->"
                for i in range(len(kinds))
            )
            if refs:
                text += f" {refs[-1]}"
            evidence.append(text)
            if "INCOMPATIBLE" in kinds:
                has_incompatible = True
            if "COMPATIBLE" in kinds:
                has_compatible = True
        if has_incompatible:
            return CompatibilityOutcome("incompatible", tuple(evidence), False, None)
        if has_compatible:
            return CompatibilityOutcome("compatible", tuple(evidence), False, None)
        return CompatibilityOutcome("unknown", (), False, "evidence_insufficient")
