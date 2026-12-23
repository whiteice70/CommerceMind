"""Knowledge documents, immutable published versions and chunks with RLS.

Revision ID: 0010_knowledge
Revises: 0009_model_ledger
Create Date: 2026-12-23
"""
from __future__ import annotations

from alembic import op

revision = "0010_knowledge"
down_revision = "0009_model_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        "CREATE SCHEMA IF NOT EXISTS knowledge",
        "REVOKE ALL ON SCHEMA knowledge FROM PUBLIC",
        "GRANT USAGE ON SCHEMA knowledge TO cm_app, cm_job_runner",
        """
        CREATE TABLE knowledge.documents (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            document_id text NOT NULL,
            title text NOT NULL,
            status text NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'published', 'withdrawn')),
            current_version integer NOT NULL DEFAULT 0 CHECK (current_version >= 0),
            withdrawn_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, document_id),
            CONSTRAINT knowledge_document_id_chk
                CHECK (document_id ~ '^[a-z0-9][a-z0-9_-]{1,39}$'),
            CONSTRAINT knowledge_document_title_chk
                CHECK (char_length(title) BETWEEN 1 AND 200),
            CONSTRAINT knowledge_document_withdrawn_chk
                CHECK ((status = 'withdrawn') = (withdrawn_at IS NOT NULL))
        )
        """,
        """
        CREATE TABLE knowledge.document_versions (
            tenant_id uuid NOT NULL,
            document_id text NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            title text NOT NULL,
            original_object_key text NOT NULL,
            original_sha256 text NOT NULL,
            content_type text NOT NULL,
            content_bytes integer NOT NULL CHECK (content_bytes > 0),
            text_sha256 text NOT NULL,
            visibility text NOT NULL CHECK (visibility IN ('public', 'internal')),
            scope_categories text[] NOT NULL DEFAULT '{}',
            scope_skus text[] NOT NULL DEFAULT '{}',
            scope_regions text[] NOT NULL DEFAULT '{}',
            scope_channels text[] NOT NULL DEFAULT '{}',
            effective_from timestamptz NOT NULL,
            effective_until timestamptz,
            published_by uuid NOT NULL,
            published_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT knowledge_version_pk PRIMARY KEY (tenant_id, document_id, version),
            CONSTRAINT knowledge_version_document_fk
                FOREIGN KEY (tenant_id, document_id)
                REFERENCES knowledge.documents (tenant_id, document_id) ON DELETE CASCADE,
            CONSTRAINT knowledge_version_title_chk
                CHECK (char_length(title) BETWEEN 1 AND 200),
            CONSTRAINT knowledge_version_sha_chk
                CHECK (original_sha256 ~ '^[0-9a-f]{64}$' AND text_sha256 ~ '^[0-9a-f]{64}$'),
            CONSTRAINT knowledge_version_window_chk
                CHECK (effective_until IS NULL OR effective_until > effective_from),
            CONSTRAINT knowledge_version_bytes_chk
                CHECK (content_bytes <= 2000000)
        )
        """,
        """
        CREATE TABLE knowledge.chunks (
            tenant_id uuid NOT NULL,
            chunk_id text NOT NULL,
            document_id text NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            chunk_index integer NOT NULL CHECK (chunk_index >= 0),
            page integer NOT NULL CHECK (page > 0),
            heading text,
            content text NOT NULL,
            embed_text text NOT NULL,
            token_count integer NOT NULL CHECK (token_count > 0 AND token_count <= 512),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT knowledge_chunk_pk PRIMARY KEY (tenant_id, chunk_id),
            CONSTRAINT knowledge_chunk_version_fk
                FOREIGN KEY (tenant_id, document_id, version)
                REFERENCES knowledge.document_versions (tenant_id, document_id, version)
                ON DELETE CASCADE,
            CONSTRAINT knowledge_chunk_unique_index
                UNIQUE (tenant_id, document_id, version, chunk_index),
            CONSTRAINT knowledge_chunk_id_chk
                CHECK (chunk_id ~ '^[a-z0-9][a-z0-9_-]{1,63}$')
        )
        """,
        "CREATE INDEX knowledge_versions_effective_idx "
        "ON knowledge.document_versions (tenant_id, effective_from, effective_until)",
        "CREATE INDEX knowledge_chunks_document_idx "
        "ON knowledge.chunks (tenant_id, document_id, version)",
        *[
            f"ALTER TABLE knowledge.{table} ENABLE ROW LEVEL SECURITY"
            for table in ("documents", "document_versions", "chunks")
        ],
        *[
            f"ALTER TABLE knowledge.{table} FORCE ROW LEVEL SECURITY"
            for table in ("documents", "document_versions", "chunks")
        ],
        *[
            f"""
            CREATE POLICY {table}_app_tenant ON knowledge.{table}
                FOR ALL TO cm_app
                USING (tenant_id = iam.current_tenant_id())
                WITH CHECK (tenant_id = iam.current_tenant_id())
            """
            for table in ("documents", "document_versions", "chunks")
        ],
        *[
            f"""
            CREATE POLICY {table}_runner_select ON knowledge.{table}
                FOR SELECT TO cm_job_runner
                USING (tenant_id = iam.current_tenant_id())
            """
            for table in ("documents", "document_versions", "chunks")
        ],
        "REVOKE ALL ON TABLE knowledge.documents, knowledge.document_versions, "
        "knowledge.chunks FROM PUBLIC",
        "GRANT SELECT, INSERT, UPDATE ON knowledge.documents TO cm_app",
        "GRANT SELECT, INSERT ON knowledge.document_versions TO cm_app",
        "GRANT SELECT, INSERT ON knowledge.chunks TO cm_app",
        "GRANT SELECT ON knowledge.documents, knowledge.document_versions, "
        "knowledge.chunks TO cm_job_runner",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP TABLE IF EXISTS knowledge.chunks",
        "DROP TABLE IF EXISTS knowledge.document_versions",
        "DROP TABLE IF EXISTS knowledge.documents",
        "DROP SCHEMA IF EXISTS knowledge",
    ):
        op.execute(statement)
