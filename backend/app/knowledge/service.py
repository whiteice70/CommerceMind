"""Authoritative knowledge documents: drafts, immutable versions, chunks.

Publishing is a short transaction that stores the original bytes in MinIO,
persists the next immutable version and its chunks, writes a single
``knowledge.published`` Outbox event and creates durable index jobs. Withdrawing
increments the version, marks the document withdrawn and emits one
``knowledge.withdrawn`` event. Retrieval always rechecks current version,
status, effective window, scope and visibility against these tables, so a stale
search index or vector collection can never make an expired, withdrawn or
superseded policy citable.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Sequence
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.iam.tenant import TenantContext, apply_tenant_context
from app.infrastructure.outbox import OutboxWriter, build_outbox_event
from app.knowledge.chunking import (
    ChunkDraft,
    ChunkingError,
    extract_text,
    normalize_content_type,
    slice_document,
)
from app.knowledge.faq_rules import (
    FAQ_ID_PATTERN,
    FAQValidationError,
    FAQInput,
    normalize_faq_language,
    normalize_faq_question,
    parse_publish_faqs,
)
from app.knowledge.storage import S3DocumentStore

DOCUMENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
_CHUNK_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_SCOPE_LOWER_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_SKU_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_SCOPE_ITEMS = 50
PUBLISH_ROLES = frozenset({"operator", "tenant_admin"})
VISIBILITIES = frozenset({"public", "internal"})
JOB_TARGETS = ("search_docs", "milvus_vectors")


class KnowledgeError(Exception):
    code = "KNOWLEDGE_ERROR"
    http_status = 400

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        super().__init__(message or self.code)


class KnowledgeInputError(KnowledgeError):
    code = "KNOWLEDGE_INPUT_INVALID"
    http_status = 422


class KnowledgeAccessDeniedError(KnowledgeError):
    code = "MEMBERSHIP_UNAVAILABLE"
    http_status = 403


class KnowledgePublishForbiddenError(KnowledgeAccessDeniedError):
    code = "KNOWLEDGE_PUBLISH_FORBIDDEN"


class KnowledgeNotFoundError(KnowledgeError):
    code = "KNOWLEDGE_NOT_FOUND"
    http_status = 404


class KnowledgeDocumentNotPublishedError(KnowledgeError):
    code = "KNOWLEDGE_NOT_PUBLISHED"
    http_status = 409


@dataclass(frozen=True)
class DocumentRecord:
    tenant_id: UUID
    document_id: str
    title: str
    status: str
    current_version: int
    withdrawn_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PublishResult:
    document_id: str
    publish_version: int
    chunk_count: int
    job_ids: tuple[int, ...]
    object_key: str
    sha256: str
    faq_count: int = 0


@dataclass(frozen=True)
class PublicFAQMatch:
    faq_id: str
    question: str
    language: str
    citation: "KnowledgeCitation"


@dataclass(frozen=True)
class WithdrawResult:
    document_id: str
    version: int
    job_ids: tuple[int, ...]
    already_withdrawn: bool


@dataclass(frozen=True)
class IndexableChunk:
    chunk_id: str
    document_id: str
    version: int
    chunk_index: int
    page: int
    heading: str | None
    content: str
    embed_text: str
    token_count: int
    title: str
    visibility: str
    scope_categories: tuple[str, ...]
    scope_skus: tuple[str, ...]
    scope_regions: tuple[str, ...]
    scope_channels: tuple[str, ...]
    effective_from: datetime
    effective_until: datetime | None


@dataclass(frozen=True)
class IndexableDocument:
    document_id: str
    version: int
    title: str
    chunks: tuple[IndexableChunk, ...]


@dataclass(frozen=True)
class KnowledgeCitation:
    tenant_id: UUID
    chunk_id: str
    document_id: str
    version: int
    title: str
    page: int
    heading: str | None
    content: str
    visibility: str
    scope_categories: tuple[str, ...]
    scope_skus: tuple[str, ...]
    scope_regions: tuple[str, ...]
    scope_channels: tuple[str, ...]
    effective_from: datetime
    effective_until: datetime | None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _require_aware(value: Any, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise KnowledgeInputError(f"{field} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _normalize_document_id(value: Any) -> str:
    if not isinstance(value, str) or not DOCUMENT_ID_PATTERN.fullmatch(value):
        raise KnowledgeInputError("document_id is invalid")
    return value


def _normalize_title(value: Any) -> str:
    if not isinstance(value, str):
        raise KnowledgeInputError("title must be a string")
    title = value.strip()
    if not title or len(title) > 200 or "\x00" in title:
        raise KnowledgeInputError("title is invalid")
    return title


def _normalize_scope(
    values: Any, field: str, *, pattern: re.Pattern[str], lower: bool = True
) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise KnowledgeInputError(f"{field} must be a sequence")
    if len(values) > _MAX_SCOPE_ITEMS:
        raise KnowledgeInputError(f"{field} has too many values")
    cleaned: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise KnowledgeInputError(f"{field} contains an invalid value")
        value = raw.strip().lower() if lower else raw.strip()
        if not pattern.fullmatch(value):
            raise KnowledgeInputError(f"{field} contains an invalid value")
        cleaned.add(value)
    return tuple(sorted(cleaned))


def _normalize_scope_query(
    value: Any, field: str, *, pattern: re.Pattern[str], lower: bool = True
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise KnowledgeInputError(f"{field} must be a string")
    normalized = value.strip().lower() if lower else value.strip()
    if not normalized or not pattern.fullmatch(normalized):
        raise KnowledgeInputError(f"{field} is invalid")
    return normalized


def _validate_query(value: Any, *, field: str = "query") -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\x00" in value:
        raise KnowledgeInputError(f"{field} is invalid")
    return value.strip()


def _row_to_document(row: Any) -> DocumentRecord:
    return DocumentRecord(
        tenant_id=row["tenant_id"],
        document_id=row["document_id"],
        title=row["title"],
        status=row["status"],
        current_version=int(row["current_version"]),
        withdrawn_at=row["withdrawn_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_citation(row: Any) -> KnowledgeCitation:
    return KnowledgeCitation(
        tenant_id=row["tenant_id"],
        chunk_id=row["chunk_id"],
        document_id=row["document_id"],
        version=int(row["version"]),
        title=row["title"],
        page=int(row["page"]),
        heading=row["heading"],
        content=row["content"],
        visibility=row["visibility"],
        scope_categories=tuple(row["scope_categories"] or ()),
        scope_skus=tuple(row["scope_skus"] or ()),
        scope_regions=tuple(row["scope_regions"] or ()),
        scope_channels=tuple(row["scope_channels"] or ()),
        effective_from=row["effective_from"],
        effective_until=row["effective_until"],
    )


class KnowledgeService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        storage: S3DocumentStore | None,
        *,
        chunk_max_tokens: int = 450,
        chunk_overlap_tokens: int = 60,
        max_document_bytes: int = 1_000_000,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not 100 <= chunk_max_tokens <= 512:
            raise ValueError("chunk_max_tokens is out of range")
        if not 0 <= chunk_overlap_tokens < chunk_max_tokens:
            raise ValueError("chunk_overlap_tokens is out of range")
        if not 1024 <= max_document_bytes <= 5_000_000:
            raise ValueError("max_document_bytes is out of range")
        self._session_factory = session_factory
        self._storage = storage
        self._chunk_max_tokens = chunk_max_tokens
        self._chunk_overlap_tokens = chunk_overlap_tokens
        self._max_document_bytes = max_document_bytes
        self._clock = clock or _utcnow

    @staticmethod
    def _require_actor(context: TenantContext) -> tuple[UUID, UUID]:
        if not isinstance(context, TenantContext):
            raise KnowledgeAccessDeniedError("tenant context is required", code="USER_CONTEXT_REQUIRED")
        if not isinstance(context.tenant_id, UUID):
            raise KnowledgeAccessDeniedError("tenant context is invalid", code="USER_CONTEXT_REQUIRED")
        if not isinstance(context.user_id, UUID):
            raise KnowledgeAccessDeniedError("user context is required", code="USER_CONTEXT_REQUIRED")
        return context.tenant_id, context.user_id

    @asynccontextmanager
    async def _tenant_tx(self, context: TenantContext):
        async with self._session_factory() as session:
            async with session.begin():
                await apply_tenant_context(session, context)
                yield session

    async def _require_membership(
        self,
        session: AsyncSession,
        tenant_id: UUID,
        user_id: UUID,
        *,
        roles: frozenset[str] | None = None,
    ) -> str:
        role = (
            await session.execute(
                text(
                    "SELECT m.role FROM iam.memberships m "
                    "JOIN iam.tenants t ON t.id = m.tenant_id AND t.status = 'active' "
                    "JOIN iam.users u ON u.id = m.user_id AND u.status = 'active' "
                    "WHERE m.tenant_id = :tenant_id AND m.user_id = :user_id"
                ),
                {"tenant_id": tenant_id, "user_id": user_id},
            )
        ).scalar_one_or_none()
        if role is None:
            raise KnowledgeAccessDeniedError("active membership is required for this tenant")
        if roles is not None and role not in roles:
            raise KnowledgePublishForbiddenError(
                "operator or tenant_admin role is required to publish knowledge"
            )
        return str(role)

    async def authorize_search(self, context: TenantContext) -> str:
        tenant_id, user_id = self._require_actor(context)
        async with self._tenant_tx(context) as session:
            return await self._require_membership(session, tenant_id, user_id)

    async def create_document(
        self, context: TenantContext, document_id: str, title: str
    ) -> DocumentRecord:
        tenant_id, user_id = self._require_actor(context)
        doc_id = _normalize_document_id(document_id)
        normalized_title = _normalize_title(title)
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id, roles=PUBLISH_ROLES)
            await session.execute(
                text(
                    "INSERT INTO knowledge.documents "
                    "(tenant_id, document_id, title, status, current_version) "
                    "VALUES (:tenant_id, :document_id, :title, 'draft', 0) "
                    "ON CONFLICT (tenant_id, document_id) DO NOTHING"
                ),
                {"tenant_id": tenant_id, "document_id": doc_id, "title": normalized_title},
            )
            row = (
                await session.execute(
                    text(
                        "SELECT tenant_id, document_id, title, status, current_version, "
                        "withdrawn_at, created_at, updated_at FROM knowledge.documents "
                        "WHERE tenant_id = :tenant_id AND document_id = :document_id"
                    ),
                    {"tenant_id": tenant_id, "document_id": doc_id},
                )
            ).mappings().one()
            return _row_to_document(row)

    async def get_document(self, context: TenantContext, document_id: str) -> DocumentRecord:
        tenant_id, user_id = self._require_actor(context)
        doc_id = _normalize_document_id(document_id)
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    text(
                        "SELECT tenant_id, document_id, title, status, current_version, "
                        "withdrawn_at, created_at, updated_at FROM knowledge.documents "
                        "WHERE tenant_id = :tenant_id AND document_id = :document_id"
                    ),
                    {"tenant_id": tenant_id, "document_id": doc_id},
                )
            ).mappings().first()
        if row is None:
            raise KnowledgeNotFoundError("knowledge document was not found")
        return _row_to_document(row)

    async def publish_document(
        self,
        context: TenantContext,
        document_id: str,
        *,
        content: bytes | str,
        content_type: str = "text/plain",
        title: str | None = None,
        visibility: str = "public",
        categories: Sequence[str] | None = None,
        skus: Sequence[str] | None = None,
        regions: Sequence[str] | None = None,
        channels: Sequence[str] | None = None,
        effective_from: datetime | None = None,
        effective_until: datetime | None = None,
        now: datetime | None = None,
        faqs: Sequence[Mapping[str, Any]] | None = None,
    ) -> PublishResult:
        tenant_id, user_id = self._require_actor(context)
        doc_id = _normalize_document_id(document_id)
        if isinstance(content, str):
            raw = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray)):
            raw = bytes(content)
        else:
            raise KnowledgeInputError("content must be bytes or text")
        if not raw:
            raise KnowledgeInputError("document content is empty")
        if len(raw) > self._max_document_bytes:
            raise KnowledgeInputError("document exceeds the size limit")
        try:
            normalized_type = normalize_content_type(content_type)
            text_content = extract_text(raw, normalized_type)
        except ChunkingError as exc:
            raise KnowledgeInputError(str(exc)) from None
        if visibility not in VISIBILITIES:
            raise KnowledgeInputError("visibility must be public or internal")
        scope_categories = _normalize_scope(
            categories, "categories", pattern=_SCOPE_LOWER_PATTERN
        )
        scope_skus = _normalize_scope(
            skus, "skus", pattern=_SKU_PATTERN, lower=False
        )
        scope_regions = _normalize_scope(
            regions, "regions", pattern=_SCOPE_LOWER_PATTERN
        )
        scope_channels = _normalize_scope(
            channels, "channels", pattern=_SCOPE_LOWER_PATTERN
        )
        current_time = _require_aware(now if now is not None else self._clock(), "now")
        start_at = (
            current_time
            if effective_from is None
            else _require_aware(effective_from, "effective_from")
        )
        end_at = (
            None
            if effective_until is None
            else _require_aware(effective_until, "effective_until")
        )
        if end_at is not None and end_at <= start_at:
            raise KnowledgeInputError("effective_until must be after effective_from")
        if self._storage is None:
            raise KnowledgeError(
                "document storage is not configured",
                code="DOCUMENT_STORAGE_UNAVAILABLE",
                http_status=503,
            )

        raw_sha = hashlib.sha256(raw).hexdigest()
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id, roles=PUBLISH_ROLES)
            existing = (
                await session.execute(
                    text(
                        "SELECT title, status, current_version FROM knowledge.documents "
                        "WHERE tenant_id = :tenant_id AND document_id = :document_id FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "document_id": doc_id},
                )
            ).mappings().first()
            if existing is None:
                raise KnowledgeNotFoundError("knowledge document was not found")
            resolved_title = _normalize_title(title) if title is not None else existing["title"]
            next_version = int(existing["current_version"]) + 1
            try:
                drafts: tuple[ChunkDraft, ...] = slice_document(
                    resolved_title,
                    text_content,
                    max_tokens=self._chunk_max_tokens,
                    overlap=self._chunk_overlap_tokens,
                )
                faq_inputs: tuple[FAQInput, ...] = parse_publish_faqs(
                    faqs, chunk_count=len(drafts)
                )
            except ChunkingError as exc:
                raise KnowledgeInputError(str(exc)) from None
            except FAQValidationError as exc:
                raise KnowledgeInputError(str(exc)) from None
            extension = "md" if normalized_type == "text/markdown" else "txt"
            object_key = (
                f"knowledge/{tenant_id}/{doc_id}/v{next_version}/{raw_sha}.{extension}"
            )
            stored = await self._storage.put(
                object_key, raw, content_type=normalized_type
            )
            await session.execute(
                text(
                    "INSERT INTO knowledge.document_versions "
                    "(tenant_id, document_id, version, title, original_object_key, "
                    "original_sha256, content_type, content_bytes, text_sha256, "
                    "visibility, scope_categories, scope_skus, scope_regions, "
                    "scope_channels, effective_from, effective_until, published_by) "
                    "VALUES (:tenant_id, :document_id, :version, :title, :object_key, "
                    ":original_sha256, :content_type, :content_bytes, :text_sha256, "
                    ":visibility, :scope_categories, :scope_skus, :scope_regions, "
                    ":scope_channels, :effective_from, :effective_until, :published_by)"
                ),
                {
                    "tenant_id": tenant_id,
                    "document_id": doc_id,
                    "version": next_version,
                    "title": resolved_title,
                    "object_key": stored.object_key,
                    "original_sha256": raw_sha,
                    "content_type": normalized_type,
                    "content_bytes": len(raw),
                    "text_sha256": hashlib.sha256(text_content.encode("utf-8")).hexdigest(),
                    "visibility": visibility,
                    "scope_categories": list(scope_categories),
                    "scope_skus": list(scope_skus),
                    "scope_regions": list(scope_regions),
                    "scope_channels": list(scope_channels),
                    "effective_from": start_at,
                    "effective_until": end_at,
                    "published_by": user_id,
                },
            )
            for index, draft in enumerate(drafts):
                chunk_id = f"{doc_id}-v{next_version}-c{index:03d}"
                if not _CHUNK_ID_PATTERN.fullmatch(chunk_id):
                    raise KnowledgeInputError("generated chunk id is invalid")
                await session.execute(
                    text(
                        "INSERT INTO knowledge.chunks "
                        "(tenant_id, chunk_id, document_id, version, chunk_index, page, "
                        "heading, content, embed_text, token_count) "
                        "VALUES (:tenant_id, :chunk_id, :document_id, :version, "
                        ":chunk_index, :page, :heading, :content, :embed_text, :token_count)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "chunk_id": chunk_id,
                        "document_id": doc_id,
                        "version": next_version,
                        "chunk_index": index,
                        "page": draft.page,
                        "heading": draft.heading,
                        "content": draft.content,
                        "embed_text": draft.embed_text,
                        "token_count": draft.token_count,
                    },
                )
            for index, faq in enumerate(faq_inputs):
                faq_id = f"{doc_id}-v{next_version}-f{index:03d}"
                if not FAQ_ID_PATTERN.fullmatch(faq_id):
                    raise KnowledgeInputError("generated FAQ id is invalid")
                chunk_id = f"{doc_id}-v{next_version}-c{faq.chunk_index:03d}"
                await session.execute(
                    text(
                        "INSERT INTO knowledge.faq_entries "
                        "(tenant_id, faq_id, document_id, version, chunk_id, question, "
                        "normalized_question, language) "
                        "VALUES (:tenant_id, :faq_id, :document_id, :version, :chunk_id, "
                        ":question, :normalized_question, :language)"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "faq_id": faq_id,
                        "document_id": doc_id,
                        "version": next_version,
                        "chunk_id": chunk_id,
                        "question": faq.question,
                        "normalized_question": faq.normalized_question,
                        "language": faq.language,
                    },
                )
            await session.execute(
                text(
                    "UPDATE knowledge.documents SET title = :title, status = 'published', "
                    "current_version = :version, withdrawn_at = NULL, updated_at = :now "
                    "WHERE tenant_id = :tenant_id AND document_id = :document_id"
                ),
                {
                    "tenant_id": tenant_id,
                    "document_id": doc_id,
                    "title": resolved_title,
                    "version": next_version,
                    "now": current_time,
                },
            )
            await OutboxWriter.enqueue(
                session,
                build_outbox_event(
                    event_type="knowledge.published",
                    tenant_id=tenant_id,
                    entity_id=doc_id,
                    source_version=next_version,
                    payload={
                        "document_id": doc_id,
                        "version": next_version,
                        "title": resolved_title,
                        "visibility": visibility,
                        "chunk_count": len(drafts),
                        "effective_from": start_at.isoformat(),
                        "effective_until": (
                            end_at.isoformat() if end_at is not None else None
                        ),
                        "object_sha256": raw_sha,
                    },
                ),
            )
            job_ids: list[int] = []
            for target in JOB_TARGETS:
                row = (
                    await session.execute(
                        text(
                            "INSERT INTO workers.jobs "
                            "(tenant_id, entity_type, entity_id, source_version, target, "
                            "operation, max_attempts) "
                            "VALUES (:tenant_id, 'knowledge', :entity_id, :version, "
                            ":target, 'upsert', 3) "
                            "ON CONFLICT (tenant_id, entity_type, entity_id, "
                            "source_version, target, operation) DO NOTHING RETURNING id"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "entity_id": doc_id,
                            "version": next_version,
                            "target": target,
                        },
                    )
                ).first()
                if row is not None:
                    job_ids.append(int(row[0]))
        return PublishResult(
            document_id=doc_id,
            publish_version=next_version,
            chunk_count=len(drafts),
            job_ids=tuple(job_ids),
            object_key=stored.object_key,
            sha256=raw_sha,
            faq_count=len(faq_inputs),
        )

    async def withdraw_document(
        self,
        context: TenantContext,
        document_id: str,
        *,
        now: datetime | None = None,
    ) -> WithdrawResult:
        tenant_id, user_id = self._require_actor(context)
        doc_id = _normalize_document_id(document_id)
        current_time = _require_aware(now if now is not None else self._clock(), "now")
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id, roles=PUBLISH_ROLES)
            existing = (
                await session.execute(
                    text(
                        "SELECT status, current_version, withdrawn_at FROM knowledge.documents "
                        "WHERE tenant_id = :tenant_id AND document_id = :document_id FOR UPDATE"
                    ),
                    {"tenant_id": tenant_id, "document_id": doc_id},
                )
            ).mappings().first()
            if existing is None:
                raise KnowledgeNotFoundError("knowledge document was not found")
            if existing["status"] == "withdrawn":
                return WithdrawResult(
                    document_id=doc_id,
                    version=int(existing["current_version"]),
                    job_ids=(),
                    already_withdrawn=True,
                )
            new_version = int(existing["current_version"]) + 1
            await session.execute(
                text(
                    "UPDATE knowledge.documents SET status = 'withdrawn', "
                    "current_version = :version, withdrawn_at = :now, updated_at = :now "
                    "WHERE tenant_id = :tenant_id AND document_id = :document_id"
                ),
                {
                    "tenant_id": tenant_id,
                    "document_id": doc_id,
                    "version": new_version,
                    "now": current_time,
                },
            )
            await OutboxWriter.enqueue(
                session,
                build_outbox_event(
                    event_type="knowledge.withdrawn",
                    tenant_id=tenant_id,
                    entity_id=doc_id,
                    source_version=new_version,
                    payload={
                        "document_id": doc_id,
                        "version": new_version,
                        "changed_fields": ["withdrawn"],
                    },
                ),
            )
            job_ids: list[int] = []
            for target in JOB_TARGETS:
                row = (
                    await session.execute(
                        text(
                            "INSERT INTO workers.jobs "
                            "(tenant_id, entity_type, entity_id, source_version, target, "
                            "operation, max_attempts) "
                            "VALUES (:tenant_id, 'knowledge', :entity_id, :version, "
                            ":target, 'delete', 3) "
                            "ON CONFLICT (tenant_id, entity_type, entity_id, "
                            "source_version, target, operation) DO NOTHING RETURNING id"
                        ),
                        {
                            "tenant_id": tenant_id,
                            "entity_id": doc_id,
                            "version": new_version,
                            "target": target,
                        },
                    )
                ).first()
                if row is not None:
                    job_ids.append(int(row[0]))
        return WithdrawResult(
            document_id=doc_id,
            version=new_version,
            job_ids=tuple(job_ids),
            already_withdrawn=False,
        )

    async def load_indexable_document(
        self, context: TenantContext, document_id: str
    ) -> IndexableDocument:
        """Load the current published version and chunks for index writing."""
        tenant_id, user_id = self._require_actor(context)
        doc_id = _normalize_document_id(document_id)
        async with self._tenant_tx(context) as session:
            await self._require_membership(session, tenant_id, user_id)
            row = (
                await session.execute(
                    text(
                        "SELECT d.status, d.current_version, v.title, v.visibility, "
                        "v.scope_categories, v.scope_skus, v.scope_regions, "
                        "v.scope_channels, v.effective_from, v.effective_until "
                        "FROM knowledge.documents d "
                        "JOIN knowledge.document_versions v "
                        "ON v.tenant_id = d.tenant_id AND v.document_id = d.document_id "
                        "AND v.version = d.current_version "
                        "WHERE d.tenant_id = :tenant_id AND d.document_id = :document_id"
                    ),
                    {"tenant_id": tenant_id, "document_id": doc_id},
                )
            ).mappings().first()
            if row is None:
                raise KnowledgeNotFoundError("knowledge document was not found")
            if row["status"] != "published":
                raise KnowledgeDocumentNotPublishedError(
                    "knowledge document is not currently published"
                )
            chunk_rows = (
                await session.execute(
                    text(
                        "SELECT chunk_id, document_id, version, chunk_index, page, "
                        "heading, content, embed_text, token_count FROM knowledge.chunks "
                        "WHERE tenant_id = :tenant_id AND document_id = :document_id "
                        "AND version = :version ORDER BY chunk_index ASC"
                    ),
                    {
                        "tenant_id": tenant_id,
                        "document_id": doc_id,
                        "version": int(row["current_version"]),
                    },
                )
            ).mappings().all()
        chunks = tuple(
            IndexableChunk(
                chunk_id=chunk["chunk_id"],
                document_id=chunk["document_id"],
                version=int(chunk["version"]),
                chunk_index=int(chunk["chunk_index"]),
                page=int(chunk["page"]),
                heading=chunk["heading"],
                content=chunk["content"],
                embed_text=chunk["embed_text"],
                token_count=int(chunk["token_count"]),
                title=row["title"],
                visibility=row["visibility"],
                scope_categories=tuple(row["scope_categories"] or ()),
                scope_skus=tuple(row["scope_skus"] or ()),
                scope_regions=tuple(row["scope_regions"] or ()),
                scope_channels=tuple(row["scope_channels"] or ()),
                effective_from=row["effective_from"],
                effective_until=row["effective_until"],
            )
            for chunk in chunk_rows
        )
        return IndexableDocument(
            document_id=doc_id,
            version=int(row["current_version"]),
            title=row["title"],
            chunks=chunks,
        )

    async def fetch_valid_chunks(
        self,
        context: TenantContext,
        chunk_ids: Sequence[str],
        *,
        allowed_visibilities: Sequence[str],
        category: str | None = None,
        sku_id: str | None = None,
        region: str | None = None,
        channel: str | None = None,
        now: datetime | None = None,
    ) -> tuple[dict[str, KnowledgeCitation], int]:
        """Recheck candidate chunk IDs against current authoritative rows."""
        tenant_id, _ = self._require_actor(context)
        if isinstance(chunk_ids, (str, bytes)) or not isinstance(chunk_ids, Sequence):
            raise KnowledgeInputError("chunk_ids must be a sequence")
        if len(chunk_ids) > 50:
            raise KnowledgeInputError("too many chunk candidates")
        normalized: list[str] = []
        for chunk_id in chunk_ids:
            if not isinstance(chunk_id, str) or not _CHUNK_ID_PATTERN.fullmatch(chunk_id):
                raise KnowledgeInputError("chunk_id is invalid")
            if chunk_id not in normalized:
                normalized.append(chunk_id)
        if not normalized:
            return {}, 0
        filters = self._normalize_filters(
            category=category, sku_id=sku_id, region=region, channel=channel
        )
        allowed = self._normalize_allowed_visibilities(allowed_visibilities)
        current = _require_aware(now if now is not None else self._clock(), "now")
        placeholders = [f":chunk_{i}" for i in range(len(normalized))]
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "now": current,
            "allowed_vis": list(allowed),
        }
        params.update({f"chunk_{i}": cid for i, cid in enumerate(normalized)})
        where = [
            "c.tenant_id = :tenant_id",
            "c.chunk_id IN (" + ", ".join(placeholders) + ")",
            "d.status = 'published'",
            "d.current_version = c.version",
            "v.visibility = ANY(CAST(:allowed_vis AS text[]))",
            "v.effective_from <= :now",
            "(v.effective_until IS NULL OR v.effective_until > :now)",
        ]
        where.extend(self._scope_conditions(filters, params))
        statement = (
            "SELECT c.tenant_id, c.chunk_id, c.document_id, c.version, c.page, "
            "c.heading, c.content, v.title, v.visibility, v.scope_categories, "
            "v.scope_skus, v.scope_regions, v.scope_channels, v.effective_from, "
            "v.effective_until "
            "FROM knowledge.chunks c "
            "JOIN knowledge.documents d ON d.tenant_id = c.tenant_id "
            "AND d.document_id = c.document_id "
            "JOIN knowledge.document_versions v ON v.tenant_id = c.tenant_id "
            "AND v.document_id = c.document_id AND v.version = c.version "
            "WHERE " + " AND ".join(where)
        )
        async with self._tenant_tx(context) as session:
            rows = (await session.execute(text(statement), params)).mappings().all()
        valid = {row["chunk_id"]: _row_to_citation(row) for row in rows}
        return valid, len(normalized) - len(valid)

    async def search_valid_chunks(
        self,
        context: TenantContext,
        query: str,
        *,
        allowed_visibilities: Sequence[str],
        category: str | None = None,
        sku_id: str | None = None,
        region: str | None = None,
        channel: str | None = None,
        limit: int = 5,
        now: datetime | None = None,
    ) -> list[KnowledgeCitation]:
        """Bounded authoritative keyword lookup over currently valid chunks."""
        tenant_id, _ = self._require_actor(context)
        normalized_query = _validate_query(query)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
            raise KnowledgeInputError("limit must be in [1, 50]")
        filters = self._normalize_filters(
            category=category, sku_id=sku_id, region=region, channel=channel
        )
        allowed = self._normalize_allowed_visibilities(allowed_visibilities)
        current = _require_aware(now if now is not None else self._clock(), "now")
        from app.search.model import escape_like

        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "now": current,
            "allowed_vis": list(allowed),
            "limit": limit,
        }
        where = [
            "c.tenant_id = :tenant_id",
            "d.status = 'published'",
            "d.current_version = c.version",
            "v.visibility = ANY(CAST(:allowed_vis AS text[]))",
            "v.effective_from <= :now",
            "(v.effective_until IS NULL OR v.effective_until > :now)",
        ]
        where.extend(self._scope_conditions(filters, params))
        terms = normalized_query.split()
        patterns: list[str] = []
        for index, term in enumerate(terms[:5]):
            params[f"q_{index}"] = "%" + escape_like(term) + "%"
            patterns.append(
                f"(v.title ILIKE :q_{index} ESCAPE '\\' OR "
                f"COALESCE(c.heading, '') ILIKE :q_{index} ESCAPE '\\' OR "
                f"c.content ILIKE :q_{index} ESCAPE '\\')"
            )
        where.append("(" + " OR ".join(patterns) + ")")
        statement = (
            "SELECT c.tenant_id, c.chunk_id, c.document_id, c.version, c.page, "
            "c.heading, c.content, v.title, v.visibility, v.scope_categories, "
            "v.scope_skus, v.scope_regions, v.scope_channels, v.effective_from, "
            "v.effective_until "
            "FROM knowledge.chunks c "
            "JOIN knowledge.documents d ON d.tenant_id = c.tenant_id "
            "AND d.document_id = c.document_id "
            "JOIN knowledge.document_versions v ON v.tenant_id = c.tenant_id "
            "AND v.document_id = c.document_id AND v.version = c.version "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY v.effective_from DESC, c.chunk_id ASC LIMIT :limit"
        )
        async with self._tenant_tx(context) as session:
            await session.execute(text("SET LOCAL statement_timeout = '1000ms'"))
            rows = (await session.execute(text(statement), params)).mappings().all()
        return [_row_to_citation(row) for row in rows]

    async def lookup_public_faq(
        self,
        context: TenantContext,
        question: str,
        *,
        language: str = "zh-cn",
        category: str | None = None,
        sku_id: str | None = None,
        region: str | None = None,
        channel: str | None = None,
        now: datetime | None = None,
    ) -> PublicFAQMatch | None:
        """Exact-match one active public FAQ bound to the current version.

        The lookup joins the authoritative document, version and chunk rows in
        the caller's tenant transaction: draft/withdrawn documents, stale
        versions, internal visibility, expired windows and mismatched scope
        can never return an FAQ answer, even while stale cache entries exist.
        """
        tenant_id, _ = self._require_actor(context)
        try:
            normalized_question = normalize_faq_question(question)
            normalized_language = normalize_faq_language(language)
        except FAQValidationError as exc:
            raise KnowledgeInputError(str(exc)) from None
        filters = self._normalize_filters(
            category=category, sku_id=sku_id, region=region, channel=channel
        )
        current = _require_aware(now if now is not None else self._clock(), "now")
        params: dict[str, Any] = {
            "tenant_id": tenant_id,
            "normalized_question": normalized_question,
            "language": normalized_language,
            "now": current,
        }
        where = [
            "f.tenant_id = :tenant_id",
            "f.normalized_question = :normalized_question",
            "f.language = :language",
            "d.status = 'published'",
            "d.current_version = f.version",
            "v.visibility = 'public'",
            "v.effective_from <= :now",
            "(v.effective_until IS NULL OR v.effective_until > :now)",
        ]
        where.extend(self._scope_conditions(filters, params))
        statement = (
            "SELECT f.faq_id, f.question, f.language, "
            "c.tenant_id, c.chunk_id, c.document_id, c.version, c.page, "
            "c.heading, c.content, v.title, v.visibility, v.scope_categories, "
            "v.scope_skus, v.scope_regions, v.scope_channels, "
            "v.effective_from, v.effective_until "
            "FROM knowledge.faq_entries f "
            "JOIN knowledge.documents d ON d.tenant_id = f.tenant_id "
            "AND d.document_id = f.document_id "
            "JOIN knowledge.document_versions v ON v.tenant_id = f.tenant_id "
            "AND v.document_id = f.document_id AND v.version = f.version "
            "JOIN knowledge.chunks c ON c.tenant_id = f.tenant_id "
            "AND c.chunk_id = f.chunk_id AND c.document_id = f.document_id "
            "AND c.version = f.version "
            "WHERE " + " AND ".join(where) + " "
            "ORDER BY v.published_at DESC, f.faq_id ASC LIMIT 1"
        )
        async with self._tenant_tx(context) as session:
            await session.execute(text("SET LOCAL statement_timeout = '1000ms'"))
            row = (await session.execute(text(statement), params)).mappings().first()
        if row is None:
            return None
        return PublicFAQMatch(
            faq_id=row["faq_id"],
            question=row["question"],
            language=row["language"],
            citation=_row_to_citation(row),
        )

    @staticmethod
    def _normalize_allowed_visibilities(values: Sequence[str]) -> tuple[str, ...]:
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise KnowledgeInputError("allowed_visibilities must be a sequence")
        allowed = [value for value in values if value in VISIBILITIES]
        if not allowed:
            raise KnowledgeInputError("allowed_visibilities is empty")
        return tuple(sorted(set(allowed)))

    @staticmethod
    def _normalize_filters(
        *,
        category: str | None,
        sku_id: str | None,
        region: str | None,
        channel: str | None,
    ) -> dict[str, str | None]:
        return {
            "category": _normalize_scope_query(
                category, "category", pattern=_SCOPE_LOWER_PATTERN
            ),
            "sku_id": _normalize_scope_query(
                sku_id, "sku_id", pattern=_SKU_PATTERN, lower=False
            ),
            "region": _normalize_scope_query(
                region, "region", pattern=_SCOPE_LOWER_PATTERN
            ),
            "channel": _normalize_scope_query(
                channel, "channel", pattern=_SCOPE_LOWER_PATTERN
            ),
        }

    @staticmethod
    def _scope_conditions(
        filters: dict[str, str | None], params: dict[str, Any]
    ) -> list[str]:
        mapping = (
            ("category", "categories"),
            ("sku_id", "skus"),
            ("region", "regions"),
            ("channel", "channels"),
        )
        conditions: list[str] = []
        for key, column in mapping:
            value = filters[key]
            field = f"v.scope_{column}"
            if value is None:
                conditions.append(f"cardinality({field}) = 0")
            else:
                params[f"scope_{key}"] = value
                conditions.append(
                    f"(cardinality({field}) = 0 OR :scope_{key} = ANY({field}))"
                )
        return conditions
