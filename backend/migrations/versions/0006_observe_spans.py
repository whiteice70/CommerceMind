"""Partitioned OTLP business spans and least-privilege Span Writer grants.

Revision ID: 0006_observe_spans
Revises: 0005_catalog_products_inventory
Create Date: 2026-12-21
"""
from __future__ import annotations

from alembic import op

revision = "0006_observe_spans"
down_revision = "0005_catalog_products"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cm_span_writer') THEN
                RAISE EXCEPTION
                    'role cm_span_writer is missing; run infra/init/postgres/init-postgres.sh first';
            END IF;
        END $$;
        """,
        "CREATE SCHEMA observe AUTHORIZATION cm_migrator",
        "REVOKE ALL ON SCHEMA observe FROM PUBLIC",
        "REVOKE ALL ON SCHEMA observe FROM cm_app",
        "GRANT USAGE ON SCHEMA observe TO cm_span_writer",
        # Span rows are append-only telemetry. The parent is partitioned by
        # start_time so retention/cleanup can drop whole time ranges.
        """
        CREATE TABLE observe.spans (
            trace_id text NOT NULL
                CHECK (trace_id ~ '^[0-9a-f]{32}$'),
            span_id text NOT NULL
                CHECK (span_id ~ '^[0-9a-f]{16}$'),
            parent_span_id text
                CHECK (parent_span_id IS NULL OR parent_span_id ~ '^[0-9a-f]{16}$'),
            name text NOT NULL
                CHECK (char_length(name) BETWEEN 1 AND 512),
            kind text NOT NULL DEFAULT 'INTERNAL'
                CHECK (kind IN ('INTERNAL', 'SERVER', 'CLIENT', 'PRODUCER', 'CONSUMER', 'UNSPECIFIED')),
            start_time timestamptz NOT NULL,
            end_time timestamptz NOT NULL,
            start_time_unix_nano bigint NOT NULL
                CHECK (start_time_unix_nano >= 0),
            end_time_unix_nano bigint NOT NULL
                CHECK (end_time_unix_nano >= start_time_unix_nano),
            duration_ms double precision NOT NULL
                CHECK (duration_ms >= 0),
            status_code text NOT NULL DEFAULT 'UNSET'
                CHECK (status_code IN ('UNSET', 'OK', 'ERROR')),
            status_message text NOT NULL DEFAULT '',
            service_name text NOT NULL DEFAULT 'unknown'
                CHECK (char_length(service_name) BETWEEN 1 AND 255),
            scope_name text,
            scope_version text,
            tenant_id uuid,
            run_id text
                CHECK (run_id IS NULL OR char_length(run_id) BETWEEN 1 AND 128),
            attributes jsonb NOT NULL DEFAULT '{}'::jsonb
                CHECK (jsonb_typeof(attributes) = 'object'),
            resource jsonb NOT NULL DEFAULT '{}'::jsonb
                CHECK (jsonb_typeof(resource) = 'object'),
            events jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(events) = 'array'),
            links jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(links) = 'array'),
            ingested_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT spans_end_after_start_chk CHECK (end_time >= start_time),
            PRIMARY KEY (start_time, trace_id, span_id)
        ) PARTITION BY RANGE (start_time)
        """,
        "CREATE TABLE observe.spans_default PARTITION OF observe.spans DEFAULT",
        """
        DO $$
        DECLARE
            i integer;
            start_month timestamp;
            end_month timestamp;
            partition_name text;
        BEGIN
            FOR i IN 0..1 LOOP
                start_month :=
                    date_trunc('month', now() AT TIME ZONE 'UTC')
                    + make_interval(months => i);
                end_month := start_month + interval '1 month';
                partition_name := 'spans_' || to_char(start_month, 'YYYYMM');
                EXECUTE format(
                    'CREATE TABLE observe.%I PARTITION OF observe.spans '
                    'FOR VALUES FROM (%L) TO (%L)',
                    partition_name,
                    start_month AT TIME ZONE 'UTC',
                    end_month AT TIME ZONE 'UTC'
                );
            END LOOP;
        END $$;
        """,
        "CREATE INDEX spans_trace_start_idx "
        "ON observe.spans (trace_id, start_time)",
        "CREATE INDEX spans_run_idx ON observe.spans (run_id, start_time) "
        "WHERE run_id IS NOT NULL",
        "CREATE INDEX spans_tenant_idx ON observe.spans (tenant_id, start_time) "
        "WHERE tenant_id IS NOT NULL",
        "CREATE INDEX spans_ingested_idx ON observe.spans (ingested_at)",
        # Append-only writer privileges: no UPDATE/DELETE/TRUNCATE/DDL.
        "GRANT SELECT, INSERT ON TABLE observe.spans TO cm_span_writer",
        "GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA observe TO cm_span_writer",
        "REVOKE UPDATE, DELETE, TRUNCATE ON TABLE observe.spans FROM cm_span_writer",
        "REVOKE UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA observe FROM cm_span_writer",
        "REVOKE CREATE ON SCHEMA observe FROM cm_span_writer",
        "REVOKE ALL ON ALL TABLES IN SCHEMA observe FROM cm_app",
        "ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA observe "
        "GRANT SELECT, INSERT ON TABLES TO cm_span_writer",
        "ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA observe "
        "REVOKE UPDATE, DELETE, TRUNCATE ON TABLES FROM cm_span_writer",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = [
        "DROP SCHEMA IF EXISTS observe CASCADE",
    ]
    for statement in statements:
        op.execute(statement)
