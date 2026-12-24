"""Catalog scope versions and per-change target requirements for readiness.

Revision ID: 0011_retrieval_cache
Revises: 0010_knowledge
Create Date: 2026-12-24
"""
from __future__ import annotations

from alembic import op

revision = "0011_retrieval_cache"
down_revision = "0010_knowledge"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        """
        CREATE TABLE catalog.scope_versions (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            scope text NOT NULL,
            current_version bigint NOT NULL DEFAULT 0 CHECK (current_version >= 0),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, scope),
            CONSTRAINT scope_versions_scope_chk
                CHECK (scope = 'all' OR scope ~ '^category:[a-z][a-z0-9_-]{1,31}$')
        )
        """,
        """
        CREATE TABLE catalog.scope_changes (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            scope text NOT NULL,
            scope_version bigint NOT NULL CHECK (scope_version > 0),
            entity_type text NOT NULL DEFAULT 'product'
                CHECK (entity_type IN ('product')),
            entity_id text NOT NULL,
            source_version integer NOT NULL CHECK (source_version > 0),
            event_type text NOT NULL,
            required_targets text[] NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT scope_changes_identity_uq
                UNIQUE (tenant_id, scope, scope_version),
            CONSTRAINT scope_changes_scope_chk
                CHECK (scope = 'all' OR scope ~ '^category:[a-z][a-z0-9_-]{1,31}$'),
            CONSTRAINT scope_changes_entity_id_chk
                CHECK (entity_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
            CONSTRAINT scope_changes_targets_chk
                CHECK (
                    cardinality(required_targets) BETWEEN 1 AND 2
                    AND required_targets <@ ARRAY['search_docs', 'milvus_vectors']::text[]
                )
        )
        """,
        "CREATE INDEX scope_changes_scope_idx "
        "ON catalog.scope_changes (tenant_id, scope, scope_version)",
        "CREATE INDEX scope_changes_entity_idx "
        "ON catalog.scope_changes (tenant_id, entity_id, source_version)",
        "ALTER TABLE catalog.scope_versions ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE catalog.scope_versions FORCE ROW LEVEL SECURITY",
        "ALTER TABLE catalog.scope_changes ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE catalog.scope_changes FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY scope_versions_app_tenant ON catalog.scope_versions
            FOR ALL TO cm_app
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        """
        CREATE POLICY scope_changes_app_tenant ON catalog.scope_changes
            FOR ALL TO cm_app
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        """
        CREATE POLICY scope_versions_runner_select ON catalog.scope_versions
            FOR SELECT TO cm_job_runner
            USING (tenant_id = iam.current_tenant_id())
        """,
        """
        CREATE POLICY scope_changes_runner_select ON catalog.scope_changes
            FOR SELECT TO cm_job_runner
            USING (tenant_id = iam.current_tenant_id())
        """,
        "REVOKE ALL ON TABLE catalog.scope_versions, catalog.scope_changes FROM PUBLIC",
        "GRANT SELECT, INSERT, UPDATE ON catalog.scope_versions TO cm_app",
        "GRANT SELECT, INSERT ON catalog.scope_changes TO cm_app",
        "GRANT SELECT ON catalog.scope_versions, catalog.scope_changes TO cm_job_runner",
        "GRANT SELECT ON catalog.inventory TO cm_job_runner",
        """
        CREATE POLICY runner_inventory_select ON catalog.inventory
            FOR SELECT TO cm_job_runner
            USING (tenant_id = iam.current_tenant_id())
        """,
        "GRANT USAGE, SELECT ON SEQUENCE catalog.scope_changes_id_seq TO cm_app",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP TABLE IF EXISTS catalog.scope_changes",
        "DROP TABLE IF EXISTS catalog.scope_versions",
    ):
        op.execute(statement)
