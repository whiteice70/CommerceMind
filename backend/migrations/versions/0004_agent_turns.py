"""Conversations, messages, runs, product batches and execution lease.

Revision ID: 0004_agent_turns
Revises: 0003_iam_auth_sessions_rbac
Create Date: 2026-12-21
"""
from __future__ import annotations

from alembic import op

revision = "0004_agent_turns"
down_revision = "0003_iam_auth_sessions_rbac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        "CREATE SCHEMA IF NOT EXISTS agent",
        "REVOKE ALL ON SCHEMA agent FROM PUBLIC",
        "GRANT USAGE ON SCHEMA agent TO cm_app",
        # Conversations are the authoritative owner row of a chat thread.
        """
        CREATE TABLE agent.conversations (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            user_id uuid NOT NULL REFERENCES iam.users(id) ON DELETE CASCADE,
            thread_id text NOT NULL UNIQUE,
            execution_version integer NOT NULL DEFAULT 0
                CHECK (execution_version >= 0),
            active_run_id uuid,
            lease_owner text,
            lease_expires_at timestamptz,
            last_committed_checkpoint_id text,
            last_committed_run_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT conversations_thread_id_format_chk
                CHECK (thread_id ~ '^cmconv-[0-9a-f]{32}$'),
            CONSTRAINT conversations_lease_pair_chk
                CHECK (
                    (active_run_id IS NULL
                     AND lease_owner IS NULL
                     AND lease_expires_at IS NULL)
                    OR
                    (active_run_id IS NOT NULL
                     AND lease_owner IS NOT NULL
                     AND lease_expires_at IS NOT NULL)
                )
        )
        """,
        "CREATE INDEX conversations_tenant_user_idx "
        "ON agent.conversations (tenant_id, user_id, created_at DESC)",
        "CREATE INDEX conversations_active_run_idx ON agent.conversations (active_run_id)",
        # Runs: one row per client_message_id per conversation.
        """
        CREATE TABLE agent.runs (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            conversation_id uuid NOT NULL REFERENCES agent.conversations(id) ON DELETE CASCADE,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            user_id uuid NOT NULL REFERENCES iam.users(id) ON DELETE CASCADE,
            client_message_id text NOT NULL,
            request_digest text NOT NULL,
            expected_execution_version integer NOT NULL
                CHECK (expected_execution_version >= 0),
            execution_version integer NOT NULL
                CHECK (execution_version > 0),
            checkpoint_version integer NOT NULL
                CHECK (checkpoint_version > 0),
            status text NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'completed', 'failed', 'reconciling')),
            trace_id text,
            last_committed_checkpoint_id text,
            committed_checkpoint_id text,
            response_message_id uuid,
            completion_snapshot jsonb,
            error_code text,
            error_reason text,
            recovery_count integer NOT NULL DEFAULT 0
                CHECK (recovery_count >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz,
            CONSTRAINT runs_client_message_id_len_chk
                CHECK (char_length(client_message_id) BETWEEN 1 AND 128),
            CONSTRAINT runs_request_digest_format_chk
                CHECK (request_digest ~ '^[0-9a-f]{64}$'),
            CONSTRAINT runs_version_order_chk
                CHECK (
                    expected_execution_version < checkpoint_version
                    AND checkpoint_version <= execution_version
                ),
            CONSTRAINT runs_completed_refs_chk
                CHECK (
                    status <> 'completed'
                    OR (
                        response_message_id IS NOT NULL
                        AND committed_checkpoint_id IS NOT NULL
                        AND completion_snapshot IS NOT NULL
                    )
                ),
            CONSTRAINT runs_conversation_client_message_uniq
                UNIQUE (conversation_id, client_message_id)
        )
        """,
        "CREATE INDEX runs_conversation_idx ON agent.runs (conversation_id, created_at DESC)",
        "CREATE INDEX runs_tenant_status_idx ON agent.runs (tenant_id, status)",
        # Visible messages: user input is written by T1; assistant output only by T2.
        """
        CREATE TABLE agent.messages (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            conversation_id uuid NOT NULL REFERENCES agent.conversations(id) ON DELETE CASCADE,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            run_id uuid NOT NULL REFERENCES agent.runs(id) ON DELETE CASCADE,
            seq bigint NOT NULL CHECK (seq > 0),
            role text NOT NULL CHECK (role IN ('user', 'assistant')),
            content text NOT NULL,
            payload jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT messages_content_len_chk
                CHECK (char_length(content) BETWEEN 1 AND 16000),
            CONSTRAINT messages_conversation_seq_uniq UNIQUE (conversation_id, seq),
            CONSTRAINT messages_run_role_uniq UNIQUE (run_id, role)
        )
        """,
        "CREATE INDEX messages_conversation_seq_idx ON agent.messages (conversation_id, seq)",
        # T2 persists the server-side product snapshot referenced by the reply.
        """
        CREATE TABLE agent.product_batches (
            id uuid PRIMARY KEY,
            conversation_id uuid NOT NULL REFERENCES agent.conversations(id) ON DELETE CASCADE,
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            run_id uuid NOT NULL REFERENCES agent.runs(id) ON DELETE CASCADE,
            message_id uuid NOT NULL REFERENCES agent.messages(id) ON DELETE CASCADE,
            message_seq bigint NOT NULL CHECK (message_seq > 0),
            goal_id uuid,
            items jsonb NOT NULL,
            degraded boolean NOT NULL DEFAULT false,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT product_batches_items_array_chk
                CHECK (jsonb_typeof(items) = 'array'),
            CONSTRAINT product_batches_run_uniq UNIQUE (run_id)
        )
        """,
        "CREATE INDEX product_batches_conversation_idx "
        "ON agent.product_batches (conversation_id, created_at)",
        # Circular references are added after both owner tables exist.
        """
        ALTER TABLE agent.conversations
            ADD CONSTRAINT conversations_active_run_fk
            FOREIGN KEY (active_run_id) REFERENCES agent.runs(id) ON DELETE SET NULL
        """,
        """
        ALTER TABLE agent.runs
            ADD CONSTRAINT runs_response_message_fk
            FOREIGN KEY (response_message_id) REFERENCES agent.messages(id)
            ON DELETE SET NULL
        """,
        # Every business row is tenant-isolated by forced RLS. User ownership is
        # additionally enforced by repositories (tenant alone is not sufficient).
        "ALTER TABLE agent.conversations ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE agent.conversations FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON agent.conversations
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        "ALTER TABLE agent.runs ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE agent.runs FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON agent.runs
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        "ALTER TABLE agent.messages ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE agent.messages FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON agent.messages
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        "ALTER TABLE agent.product_batches ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE agent.product_batches FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON agent.product_batches
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        # Runtime role: DML only; history/runs are never hard-deleted by the app.
        "GRANT SELECT, INSERT, UPDATE ON TABLE agent.conversations TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON TABLE agent.runs TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON TABLE agent.messages TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON TABLE agent.product_batches TO cm_app",
        "REVOKE DELETE ON TABLE agent.conversations FROM cm_app",
        "REVOKE DELETE ON TABLE agent.runs FROM cm_app",
        "REVOKE DELETE ON TABLE agent.messages FROM cm_app",
        "REVOKE DELETE ON TABLE agent.product_batches FROM cm_app",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = [
        "DROP TABLE IF EXISTS agent.product_batches",
        "ALTER TABLE IF EXISTS agent.runs DROP CONSTRAINT IF EXISTS runs_response_message_fk",
        "ALTER TABLE IF EXISTS agent.conversations "
        "DROP CONSTRAINT IF EXISTS conversations_active_run_fk",
        "DROP TABLE IF EXISTS agent.messages",
        "DROP TABLE IF EXISTS agent.runs",
        "DROP TABLE IF EXISTS agent.conversations",
        "DROP SCHEMA IF EXISTS agent",
    ]
    for statement in statements:
        op.execute(statement)
