"""Transactional outbox table, tenant RLS and least-privilege publisher grants.

Revision ID: 0007_events_outbox
Revises: 0006_observe_spans
Create Date: 2026-12-21
"""
from __future__ import annotations

from alembic import op

revision = "0007_events_outbox"
down_revision = "0006_observe_spans"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cm_outbox_publisher') THEN
                RAISE EXCEPTION
                    'role cm_outbox_publisher is missing; run infra/init/postgres/init-postgres.sh first';
            END IF;
        END
        $$;
        """,
        "CREATE SCHEMA IF NOT EXISTS events",
        "REVOKE ALL ON SCHEMA events FROM PUBLIC",
        "GRANT USAGE ON SCHEMA events TO cm_app, cm_outbox_publisher",
        """
        CREATE TABLE events.outbox (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            event_id uuid NOT NULL UNIQUE,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            topic text NOT NULL,
            event_type text NOT NULL,
            entity_type text NOT NULL,
            entity_id text NOT NULL,
            source_version integer NOT NULL CHECK (source_version > 0),
            partition_key text NOT NULL,
            payload jsonb NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            available_at timestamptz NOT NULL DEFAULT now(),
            claimed_by text,
            lease_until timestamptz,
            publish_attempts integer NOT NULL DEFAULT 0 CHECK (publish_attempts >= 0),
            last_attempt_at timestamptz,
            last_error text,
            published_at timestamptz,
            CONSTRAINT outbox_topic_chk CHECK (topic IN (
                'product.events', 'inventory.events', 'order.events',
                'knowledge.events', 'agent.completed'
            )),
            CONSTRAINT outbox_event_type_chk CHECK (event_type IN (
                'product.updated', 'product.unpublished', 'product.deleted',
                'inventory.changed', 'knowledge.published', 'knowledge.withdrawn',
                'knowledge.deleted', 'order.created', 'order.cancelled',
                'agent.completed'
            )),
            CONSTRAINT outbox_entity_type_chk CHECK (entity_type IN (
                'product', 'inventory', 'knowledge', 'order', 'agent'
            )),
            CONSTRAINT outbox_entity_id_chk
                CHECK (entity_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$'),
            CONSTRAINT outbox_partition_key_len_chk
                CHECK (char_length(partition_key) BETWEEN 1 AND 256),
            CONSTRAINT outbox_payload_object_chk
                CHECK (jsonb_typeof(payload) = 'object'),
            CONSTRAINT outbox_last_error_len_chk
                CHECK (last_error IS NULL OR char_length(last_error) <= 128),
            CONSTRAINT outbox_claim_pair_chk
                CHECK ((claimed_by IS NULL) = (lease_until IS NULL))
        )
        """,
        "CREATE INDEX outbox_pending_idx ON events.outbox (available_at, id) "
        "WHERE published_at IS NULL",
        "CREATE INDEX outbox_tenant_id_idx ON events.outbox (tenant_id, id)",
        "ALTER TABLE events.outbox ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE events.outbox FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY outbox_tenant_isolation ON events.outbox
            FOR ALL TO cm_app
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        """
        CREATE POLICY outbox_publisher_access ON events.outbox
            FOR ALL TO cm_outbox_publisher
            USING (true)
            WITH CHECK (true)
        """,
        "REVOKE ALL ON TABLE events.outbox FROM PUBLIC",
        # Business role: append-only own-tenant rows; no update/delete/DDL.
        "GRANT SELECT, INSERT ON TABLE events.outbox TO cm_app",
        "GRANT USAGE, SELECT ON SEQUENCE events.outbox_id_seq TO cm_app",
        # Publisher role: read all committed rows + update delivery bookkeeping only.
        "GRANT SELECT ON TABLE events.outbox TO cm_outbox_publisher",
        "GRANT UPDATE ("
        "claimed_by, lease_until, publish_attempts, last_attempt_at, "
        "last_error, published_at"
        ") ON TABLE events.outbox TO cm_outbox_publisher",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = [
        "DROP TABLE IF EXISTS events.outbox",
        "DROP SCHEMA IF EXISTS events",
    ]
    for statement in statements:
        op.execute(statement)
