"""Inbox, durable jobs, progress, tombstones and isolated test targets.

Revision ID: 0008_workers_inbox_jobs
Revises: 0007_events_outbox
Create Date: 2026-12-22
"""
from __future__ import annotations

from alembic import op

revision = "0008_workers_inbox_jobs"
down_revision = "0007_events_outbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cm_job_runner') THEN
                RAISE EXCEPTION 'role cm_job_runner is missing; run infra init first';
            END IF;
        END
        $$;
        """,
        "CREATE SCHEMA IF NOT EXISTS workers",
        "REVOKE ALL ON SCHEMA workers FROM PUBLIC",
        "GRANT USAGE ON SCHEMA workers TO cm_app, cm_job_runner",
        "GRANT USAGE ON SCHEMA iam, catalog TO cm_job_runner",
        "GRANT SELECT ON iam.tenants, catalog.products TO cm_job_runner",
        "GRANT EXECUTE ON FUNCTION iam.current_tenant_id() TO cm_job_runner",
        """
        CREATE POLICY workers_runner_tenant_select ON iam.tenants
            FOR SELECT TO cm_job_runner
            USING (id = iam.current_tenant_id())
        """,
        """
        CREATE POLICY workers_runner_product_select ON catalog.products
            FOR SELECT TO cm_job_runner
            USING (tenant_id = iam.current_tenant_id())
        """,
        """
        CREATE TABLE workers.inbox (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            consumer_group text NOT NULL,
            event_id uuid NOT NULL,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
            event_type text NOT NULL,
            entity_type text NOT NULL,
            entity_id text NOT NULL,
            source_version integer NOT NULL CHECK (source_version > 0),
            payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
            processed_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT inbox_group_event_uq UNIQUE (consumer_group, event_id)
        )
        """,
        "CREATE INDEX inbox_tenant_idx ON workers.inbox (tenant_id)",
        """
        CREATE TABLE workers.jobs (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
            entity_type text NOT NULL,
            entity_id text NOT NULL,
            source_version integer NOT NULL CHECK (source_version > 0),
            target text NOT NULL CHECK (target IN ('search_docs', 'milvus_vectors')),
            operation text NOT NULL CHECK (operation IN ('upsert', 'delete')),
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'dead')),
            execution_version integer NOT NULL DEFAULT 0 CHECK (execution_version >= 0),
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            max_attempts integer NOT NULL DEFAULT 3 CHECK (max_attempts BETWEEN 1 AND 20),
            claimed_by text,
            lease_until timestamptz,
            next_run_at timestamptz NOT NULL DEFAULT now(),
            last_error text,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT jobs_identity_uq UNIQUE
                (tenant_id, entity_type, entity_id, source_version, target, operation),
            CONSTRAINT jobs_lease_pair_chk CHECK ((claimed_by IS NULL) = (lease_until IS NULL))
        )
        """,
        "CREATE INDEX jobs_pending_idx ON workers.jobs (next_run_at, id) "
        "WHERE status IN ('pending', 'running', 'failed')",
        "CREATE INDEX jobs_entity_idx ON workers.jobs (tenant_id, entity_type, entity_id, target)",
        """
        CREATE TABLE workers.progress (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
            entity_type text NOT NULL,
            entity_id text NOT NULL,
            target text NOT NULL CHECK (target IN ('search_docs', 'milvus_vectors')),
            contiguous_version integer NOT NULL DEFAULT 0 CHECK (contiguous_version >= 0),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, entity_type, entity_id, target)
        )
        """,
        """
        CREATE TABLE workers.product_tombstones (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
            sku_id text NOT NULL,
            deleted_version integer NOT NULL CHECK (deleted_version > 0),
            deleted_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, sku_id)
        )
        """,
        """
        CREATE TABLE workers.target_search_docs (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
            entity_id text NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            document jsonb NOT NULL,
            deleted boolean NOT NULL DEFAULT false,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, entity_id)
        )
        """,
        """
        CREATE TABLE workers.target_milvus_vectors (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id),
            entity_id text NOT NULL,
            version integer NOT NULL CHECK (version > 0),
            vector jsonb NOT NULL,
            deleted boolean NOT NULL DEFAULT false,
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, entity_id)
        )
        """,
        # RLS on every worker table.
        *[
            f"ALTER TABLE workers.{table} ENABLE ROW LEVEL SECURITY"
            for table in (
                "inbox", "jobs", "progress", "product_tombstones",
                "target_search_docs", "target_milvus_vectors",
            )
        ],
        *[
            f"ALTER TABLE workers.{table} FORCE ROW LEVEL SECURITY"
            for table in (
                "inbox", "jobs", "progress", "product_tombstones",
                "target_search_docs", "target_milvus_vectors",
            )
        ],
        *[
            f"""
            CREATE POLICY {table}_app_tenant ON workers.{table}
                FOR ALL TO cm_app
                USING (tenant_id = iam.current_tenant_id())
                WITH CHECK (tenant_id = iam.current_tenant_id())
            """
            for table in (
                "inbox", "jobs", "progress", "product_tombstones",
                "target_search_docs", "target_milvus_vectors",
            )
        ],
        *[
            f"""
            CREATE POLICY {table}_runner_tenant ON workers.{table}
                FOR ALL TO cm_job_runner
                USING (
                    tenant_id IS NOT NULL
                    AND tenant_id = iam.current_tenant_id()
                )
                WITH CHECK (
                    tenant_id IS NOT NULL
                    AND tenant_id = iam.current_tenant_id()
                )
            """
            for table in (
                "inbox", "progress", "product_tombstones",
                "target_search_docs", "target_milvus_vectors",
            )
        ],
        """
        CREATE POLICY jobs_runner_system ON workers.jobs
            FOR ALL TO cm_job_runner
            USING (tenant_id IS NOT NULL)
            WITH CHECK (tenant_id IS NOT NULL)
        """,
        "REVOKE ALL ON TABLE workers.inbox, workers.jobs, workers.progress, "
        "workers.product_tombstones, workers.target_search_docs, "
        "workers.target_milvus_vectors FROM PUBLIC",
        "GRANT SELECT, INSERT ON workers.inbox TO cm_app",
        "GRANT USAGE, SELECT ON SEQUENCE workers.inbox_id_seq TO cm_app",
        "GRANT SELECT, INSERT ON workers.jobs TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON workers.product_tombstones TO cm_app",
        "GRANT SELECT ON workers.progress TO cm_app",
        "GRANT USAGE, SELECT ON SEQUENCE workers.jobs_id_seq TO cm_app",
        "GRANT SELECT, UPDATE ON workers.jobs TO cm_job_runner",
        "GRANT SELECT, INSERT, UPDATE ON workers.inbox, workers.progress, "
        "workers.product_tombstones, workers.target_search_docs, "
        "workers.target_milvus_vectors TO cm_job_runner",
        "GRANT USAGE, SELECT ON SEQUENCE workers.inbox_id_seq, workers.jobs_id_seq "
        "TO cm_job_runner",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP TABLE IF EXISTS workers.target_milvus_vectors",
        "DROP TABLE IF EXISTS workers.target_search_docs",
        "DROP TABLE IF EXISTS workers.product_tombstones",
        "DROP TABLE IF EXISTS workers.progress",
        "DROP TABLE IF EXISTS workers.jobs",
        "DROP TABLE IF EXISTS workers.inbox",
        "DROP SCHEMA IF EXISTS workers",
    ):
        op.execute(statement)
