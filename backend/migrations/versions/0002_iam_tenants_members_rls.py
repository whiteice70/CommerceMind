"""Tenant, user, membership tables with forced row-level security.

Revision ID: 0002_iam_tenants_members_rls
Revises: 0001_baseline
Create Date: 2026-12-21
"""
from __future__ import annotations

from alembic import op

revision = "0002_iam_tenants_members_rls"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        "CREATE SCHEMA IF NOT EXISTS iam",
        "REVOKE ALL ON SCHEMA iam FROM PUBLIC",
        "GRANT USAGE ON SCHEMA iam TO cm_app",
        """
        CREATE TABLE iam.tenants (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            slug text NOT NULL UNIQUE,
            name text NOT NULL,
            status text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'suspended')),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT tenants_slug_format_chk
                CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,62}$')
        )
        """,
        """
        CREATE TABLE iam.users (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            email text NOT NULL,
            display_name text NOT NULL,
            status text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'disabled')),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """,
        "CREATE UNIQUE INDEX users_email_lower_uidx ON iam.users (lower(email))",
        """
        CREATE TABLE iam.memberships (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            user_id uuid NOT NULL REFERENCES iam.users(id) ON DELETE CASCADE,
            role text NOT NULL
                CHECK (role IN ('consumer', 'operator', 'support', 'tenant_admin')),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, user_id)
        )
        """,
        "CREATE INDEX memberships_user_id_idx ON iam.memberships (user_id)",
        """
        CREATE TABLE iam.security_events (
            id bigserial PRIMARY KEY,
            occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            event_type text NOT NULL,
            reason text NOT NULL,
            request_id text,
            tenant_id uuid,
            actor_user_id uuid
        )
        """,
        """
        CREATE OR REPLACE FUNCTION iam.current_tenant_id()
        RETURNS uuid
        LANGUAGE sql
        STABLE
        SET search_path = pg_catalog
        AS $$
            SELECT NULLIF(current_setting('app.tenant_id', true), '')::uuid
        $$
        """,
        """
        CREATE OR REPLACE FUNCTION iam.current_user_id()
        RETURNS uuid
        LANGUAGE sql
        STABLE
        SET search_path = pg_catalog
        AS $$
            SELECT NULLIF(current_setting('app.user_id', true), '')::uuid
        $$
        """,
        """
        CREATE OR REPLACE FUNCTION iam.record_security_event(
            p_event_type text,
            p_reason text,
            p_request_id text DEFAULT NULL,
            p_tenant_id uuid DEFAULT NULL,
            p_actor_user_id uuid DEFAULT NULL
        )
        RETURNS void
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = pg_catalog, iam
        AS $$
        BEGIN
            IF p_event_type IS NULL OR length(p_event_type) = 0 OR length(p_event_type) > 100 THEN
                RAISE EXCEPTION 'invalid security event type';
            END IF;
            IF p_reason IS NULL OR length(p_reason) = 0 OR length(p_reason) > 500 THEN
                RAISE EXCEPTION 'invalid security event reason';
            END IF;
            INSERT INTO iam.security_events
                (event_type, reason, request_id, tenant_id, actor_user_id)
            VALUES
                (p_event_type, p_reason, left(p_request_id, 128), p_tenant_id, p_actor_user_id);
        END;
        $$
        """,
        "REVOKE ALL ON FUNCTION iam.current_tenant_id() FROM PUBLIC",
        "REVOKE ALL ON FUNCTION iam.current_user_id() FROM PUBLIC",
        """
        REVOKE ALL ON FUNCTION iam.record_security_event(text, text, text, uuid, uuid)
        FROM PUBLIC
        """,
        "GRANT EXECUTE ON FUNCTION iam.current_tenant_id() TO cm_app",
        "GRANT EXECUTE ON FUNCTION iam.current_user_id() TO cm_app",
        """
        GRANT EXECUTE ON FUNCTION iam.record_security_event(text, text, text, uuid, uuid)
        TO cm_app
        """,
        "REVOKE ALL ON TABLE iam.security_events FROM PUBLIC, cm_app",
        "REVOKE ALL ON SEQUENCE iam.security_events_id_seq FROM PUBLIC, cm_app",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE iam.tenants TO cm_app",
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE iam.memberships TO cm_app",
        "GRANT SELECT, UPDATE ON TABLE iam.users TO cm_app",
        "ALTER TABLE iam.tenants ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE iam.tenants FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON iam.tenants
            FOR ALL
            USING (id = iam.current_tenant_id())
            WITH CHECK (id = iam.current_tenant_id())
        """,
        "ALTER TABLE iam.memberships ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE iam.memberships FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON iam.memberships
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        "ALTER TABLE iam.users ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE iam.users FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_member_select ON iam.users
            FOR SELECT
            USING (
                EXISTS (
                    SELECT 1
                    FROM iam.memberships m
                    WHERE m.user_id = iam.users.id
                      AND m.tenant_id = iam.current_tenant_id()
                )
            )
        """,
        """
        CREATE POLICY tenant_member_update ON iam.users
            FOR UPDATE
            USING (
                EXISTS (
                    SELECT 1
                    FROM iam.memberships m
                    WHERE m.user_id = iam.users.id
                      AND m.tenant_id = iam.current_tenant_id()
                )
            )
            WITH CHECK (
                EXISTS (
                    SELECT 1
                    FROM iam.memberships m
                    WHERE m.user_id = iam.users.id
                      AND m.tenant_id = iam.current_tenant_id()
                )
            )
        """,
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA iam
            GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO cm_app
        """,
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA iam
            GRANT USAGE, SELECT ON SEQUENCES TO cm_app
        """,
        """
        ALTER DEFAULT PRIVILEGES FOR ROLE cm_migrator IN SCHEMA iam
            GRANT EXECUTE ON FUNCTIONS TO cm_app
        """,
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = [
        "DROP POLICY IF EXISTS tenant_member_update ON iam.users",
        "DROP POLICY IF EXISTS tenant_member_select ON iam.users",
        "DROP POLICY IF EXISTS tenant_isolation ON iam.memberships",
        "DROP POLICY IF EXISTS tenant_isolation ON iam.tenants",
        "DROP TABLE IF EXISTS iam.security_events",
        "DROP TABLE IF EXISTS iam.memberships",
        "DROP TABLE IF EXISTS iam.users",
        "DROP TABLE IF EXISTS iam.tenants",
        "DROP FUNCTION IF EXISTS iam.record_security_event(text, text, text, uuid, uuid)",
        "DROP FUNCTION IF EXISTS iam.current_user_id()",
        "DROP FUNCTION IF EXISTS iam.current_tenant_id()",
        "DROP SCHEMA IF EXISTS iam",
    ]
    for statement in statements:
        op.execute(statement)
