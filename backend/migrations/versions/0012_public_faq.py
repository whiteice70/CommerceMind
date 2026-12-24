"""Public exact FAQ entries bound to immutable knowledge document versions.

Revision ID: 0012_public_faq
Revises: 0011_retrieval_cache
Create Date: 2026-12-24
"""
from __future__ import annotations

from alembic import op

revision = "0012_public_faq"
down_revision = "0011_retrieval_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        """
        CREATE TABLE knowledge.faq_entries (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            faq_id text NOT NULL,
            document_id text NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            chunk_id text NOT NULL,
            question text NOT NULL,
            normalized_question text NOT NULL,
            language text NOT NULL DEFAULT 'zh-cn',
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT knowledge_faq_pk PRIMARY KEY (tenant_id, faq_id),
            CONSTRAINT knowledge_faq_id_chk
                CHECK (faq_id ~ '^[a-z0-9][a-z0-9_-]{1,79}$'),
            CONSTRAINT knowledge_faq_question_chk
                CHECK (char_length(question) BETWEEN 1 AND 200),
            CONSTRAINT knowledge_faq_normalized_chk
                CHECK (char_length(normalized_question) BETWEEN 1 AND 200),
            CONSTRAINT knowledge_faq_language_chk
                CHECK (language ~ '^[a-z]{2}(-[a-z0-9]{2,8})?$'),
            CONSTRAINT knowledge_faq_version_fk
                FOREIGN KEY (tenant_id, document_id, version)
                REFERENCES knowledge.document_versions (tenant_id, document_id, version)
                ON DELETE CASCADE,
            CONSTRAINT knowledge_faq_chunk_fk
                FOREIGN KEY (tenant_id, chunk_id)
                REFERENCES knowledge.chunks (tenant_id, chunk_id)
                ON DELETE CASCADE,
            CONSTRAINT knowledge_faq_unique_question
                UNIQUE (tenant_id, document_id, version, normalized_question, language)
        )
        """,
        "CREATE INDEX knowledge_faq_lookup_idx "
        "ON knowledge.faq_entries (tenant_id, normalized_question, language)",
        "CREATE INDEX knowledge_faq_document_idx "
        "ON knowledge.faq_entries (tenant_id, document_id, version)",
        "ALTER TABLE knowledge.faq_entries ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE knowledge.faq_entries FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY faq_entries_app_tenant ON knowledge.faq_entries
            FOR ALL TO cm_app
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        """
        CREATE POLICY faq_entries_runner_select ON knowledge.faq_entries
            FOR SELECT TO cm_job_runner
            USING (tenant_id = iam.current_tenant_id())
        """,
        "REVOKE ALL ON TABLE knowledge.faq_entries FROM PUBLIC",
        "GRANT SELECT, INSERT ON knowledge.faq_entries TO cm_app",
        "GRANT SELECT ON knowledge.faq_entries TO cm_job_runner",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS knowledge.faq_entries")
