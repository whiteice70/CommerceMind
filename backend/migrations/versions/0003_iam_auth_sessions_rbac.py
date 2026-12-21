"""Password hashes, auth sessions/refresh tokens and auth lookup helpers.

Revision ID: 0003_iam_auth_sessions_rbac
Revises: 0002_iam_tenants_members_rls
Create Date: 2026-12-21
"""
from __future__ import annotations

from alembic import op

revision = "0003_iam_auth_sessions_rbac"
down_revision = "0002_iam_tenants_members_rls"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        "ALTER TABLE iam.users ADD COLUMN password_hash text",
        "ALTER TABLE iam.users ADD COLUMN password_changed_at timestamptz",
        """
        ALTER TABLE iam.users
            ADD CONSTRAINT users_password_hash_len_chk
            CHECK (
                password_hash IS NULL
                OR char_length(password_hash) BETWEEN 20 AND 100
            )
        """,
        # Auth sessions and refresh tokens are global authentication infrastructure,
        # not tenant-owned business rows. They are never exposed to browser code and
        # store only SHA-256 digests of refresh tokens. Business tables keep forced RLS.
        """
        CREATE TABLE iam.auth_sessions (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id uuid NOT NULL REFERENCES iam.users(id) ON DELETE CASCADE,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            session_version integer NOT NULL DEFAULT 1 CHECK (session_version > 0),
            status text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            revoked_at timestamptz,
            revoked_reason text
        )
        """,
        "CREATE INDEX auth_sessions_user_idx ON iam.auth_sessions (user_id)",
        "CREATE INDEX auth_sessions_tenant_idx ON iam.auth_sessions (tenant_id)",
        """
        CREATE TABLE iam.refresh_tokens (
            token_hash text PRIMARY KEY,
            session_id uuid NOT NULL REFERENCES iam.auth_sessions(id) ON DELETE CASCADE,
            issued_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            rotated_at timestamptz,
            revoked_at timestamptz,
            replaced_by_hash text,
            CONSTRAINT refresh_tokens_hash_format
                CHECK (token_hash ~ '^[0-9a-f]{64}$'),
            CONSTRAINT refresh_tokens_replaced_hash_format
                CHECK (replaced_by_hash IS NULL OR replaced_by_hash ~ '^[0-9a-f]{64}$'),
            CONSTRAINT refresh_tokens_expiry_after_issue
                CHECK (expires_at > issued_at)
        )
        """,
        "CREATE INDEX refresh_tokens_session_idx ON iam.refresh_tokens (session_id)",
        # Migration 0002 granted default DML on future iam tables; auth tables are
        # append/update only for cm_app (no hard delete; session revocation is an update).
        "REVOKE DELETE ON TABLE iam.auth_sessions FROM cm_app",
        "REVOKE DELETE ON TABLE iam.refresh_tokens FROM cm_app",
        "GRANT SELECT, INSERT, UPDATE ON TABLE iam.auth_sessions TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON TABLE iam.refresh_tokens TO cm_app",
        # Narrow, audited bypass for pre-login lookups: policies apply only to the
        # function owner role (cm_migrator) while app.auth_lookup is transaction-local.
        """
        CREATE POLICY auth_lookup_users ON iam.users
            FOR SELECT
            TO cm_migrator
            USING (current_setting('app.auth_lookup', true) = 'on')
        """,
        """
        CREATE POLICY auth_lookup_memberships ON iam.memberships
            FOR SELECT
            TO cm_migrator
            USING (current_setting('app.auth_lookup', true) = 'on')
        """,
        """
        CREATE POLICY auth_lookup_tenants ON iam.tenants
            FOR SELECT
            TO cm_migrator
            USING (current_setting('app.auth_lookup', true) = 'on')
        """,
        """
        CREATE OR REPLACE FUNCTION iam.auth_find_user_by_email(p_email text)
        RETURNS TABLE (
            user_id uuid,
            email text,
            display_name text,
            password_hash text,
            user_status text
        )
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, iam
        AS $$
        BEGIN
            IF p_email IS NULL OR length(trim(p_email)) = 0 THEN
                RETURN;
            END IF;
            PERFORM set_config('app.auth_lookup', 'on', true);
            RETURN QUERY
                SELECT u.id, u.email, u.display_name, u.password_hash, u.status
                FROM iam.users u
                WHERE lower(u.email) = lower(trim(p_email))
                LIMIT 1;
            PERFORM set_config('app.auth_lookup', 'off', true);
        END;
        $$
        """,
        """
        CREATE OR REPLACE FUNCTION iam.auth_memberships_for_user(p_user_id uuid)
        RETURNS TABLE (
            tenant_id uuid,
            tenant_slug text,
            tenant_name text,
            tenant_status text,
            role text,
            user_id uuid,
            user_status text
        )
        LANGUAGE plpgsql
        VOLATILE
        SECURITY DEFINER
        SET search_path = pg_catalog, iam
        AS $$
        BEGIN
            IF p_user_id IS NULL THEN
                RETURN;
            END IF;
            PERFORM set_config('app.auth_lookup', 'on', true);
            RETURN QUERY
                SELECT t.id, t.slug, t.name, t.status, m.role, u.id, u.status
                FROM iam.memberships m
                JOIN iam.tenants t ON t.id = m.tenant_id
                JOIN iam.users u ON u.id = m.user_id
                WHERE m.user_id = p_user_id
                ORDER BY t.slug;
            PERFORM set_config('app.auth_lookup', 'off', true);
        END;
        $$
        """,
        "REVOKE ALL ON FUNCTION iam.auth_find_user_by_email(text) FROM PUBLIC",
        "REVOKE ALL ON FUNCTION iam.auth_memberships_for_user(uuid) FROM PUBLIC",
        "GRANT EXECUTE ON FUNCTION iam.auth_find_user_by_email(text) TO cm_app",
        "GRANT EXECUTE ON FUNCTION iam.auth_memberships_for_user(uuid) TO cm_app",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = [
        "DROP POLICY IF EXISTS auth_lookup_tenants ON iam.tenants",
        "DROP POLICY IF EXISTS auth_lookup_memberships ON iam.memberships",
        "DROP POLICY IF EXISTS auth_lookup_users ON iam.users",
        "DROP FUNCTION IF EXISTS iam.auth_memberships_for_user(uuid)",
        "DROP FUNCTION IF EXISTS iam.auth_find_user_by_email(text)",
        "DROP TABLE IF EXISTS iam.refresh_tokens",
        "DROP TABLE IF EXISTS iam.auth_sessions",
        "ALTER TABLE iam.users DROP CONSTRAINT IF EXISTS users_password_hash_len_chk",
        "ALTER TABLE iam.users DROP COLUMN IF EXISTS password_changed_at",
        "ALTER TABLE iam.users DROP COLUMN IF EXISTS password_hash",
    ]
    for statement in statements:
        op.execute(statement)
