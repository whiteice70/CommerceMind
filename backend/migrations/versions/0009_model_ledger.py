"""Model rate cards, run budgets, attempt reservations and settlement ledger.

Revision ID: 0009_model_ledger
Revises: 0008_workers_inbox_jobs
Create Date: 2026-12-22
"""
from __future__ import annotations

from alembic import op

revision = "0009_model_ledger"
down_revision = "0008_workers_inbox_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        "CREATE SCHEMA IF NOT EXISTS model",
        "REVOKE ALL ON SCHEMA model FROM PUBLIC",
        "GRANT USAGE ON SCHEMA model TO cm_app",
        """
        CREATE TABLE model.rate_cards (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            provider text NOT NULL,
            model text NOT NULL,
            currency text NOT NULL DEFAULT 'CNY'
                CHECK (currency ~ '^[A-Z]{3}$'),
            input_per_million_minor bigint NOT NULL
                CHECK (input_per_million_minor >= 0),
            cached_read_per_million_minor bigint NOT NULL
                CHECK (cached_read_per_million_minor >= 0),
            output_per_million_minor bigint NOT NULL
                CHECK (output_per_million_minor >= 0),
            simulated boolean NOT NULL DEFAULT false,
            effective_from timestamptz NOT NULL,
            effective_until timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT rate_cards_window_chk
                CHECK (effective_until IS NULL OR effective_until > effective_from),
            CONSTRAINT rate_cards_identity_uq
                UNIQUE (provider, model, currency, effective_from)
        )
        """,
        "CREATE INDEX rate_cards_lookup_idx ON model.rate_cards "
        "(provider, model, currency, effective_from DESC)",
        """
        INSERT INTO model.rate_cards
            (provider, model, currency, input_per_million_minor,
             cached_read_per_million_minor, output_per_million_minor,
             simulated, effective_from, effective_until)
        VALUES
            ('fixture-primary', 'cm-primary-v1', 'CNY', 2000, 500, 6000,
             true, '2026-01-01T00:00:00Z', NULL),
            ('fixture-backup', 'cm-backup-v1', 'CNY', 1500, 400, 5000,
             true, '2026-01-01T00:00:00Z', NULL)
        ON CONFLICT (provider, model, currency, effective_from) DO NOTHING
        """,
        """
        CREATE TABLE model.run_budgets (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            run_id uuid NOT NULL,
            user_id uuid NOT NULL REFERENCES iam.users(id) ON DELETE CASCADE,
            currency text NOT NULL DEFAULT 'CNY' CHECK (currency ~ '^[A-Z]{3}$'),
            limit_minor bigint NOT NULL CHECK (limit_minor >= 0),
            settled_minor bigint NOT NULL DEFAULT 0 CHECK (settled_minor >= 0),
            reserved_minor bigint NOT NULL DEFAULT 0 CHECK (reserved_minor >= 0),
            version bigint NOT NULL DEFAULT 1 CHECK (version > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, run_id),
            CONSTRAINT run_budgets_total_chk
                CHECK (settled_minor + reserved_minor <= limit_minor)
        )
        """,
        "CREATE INDEX run_budgets_user_idx ON model.run_budgets (tenant_id, user_id)",
        """
        CREATE TABLE model.reservations (
            attempt_id uuid PRIMARY KEY,
            tenant_id uuid NOT NULL,
            run_id uuid NOT NULL,
            user_id uuid NOT NULL REFERENCES iam.users(id) ON DELETE CASCADE,
            provider text NOT NULL,
            model text NOT NULL,
            currency text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
            rate_card_id uuid NOT NULL REFERENCES model.rate_cards(id),
            input_rate_per_million bigint NOT NULL CHECK (input_rate_per_million >= 0),
            cached_rate_per_million bigint NOT NULL CHECK (cached_rate_per_million >= 0),
            output_rate_per_million bigint NOT NULL CHECK (output_rate_per_million >= 0),
            input_token_limit integer NOT NULL CHECK (input_token_limit > 0),
            output_token_limit integer NOT NULL CHECK (output_token_limit > 0),
            reserved_minor bigint NOT NULL CHECK (reserved_minor > 0),
            settled_minor bigint NOT NULL DEFAULT 0 CHECK (settled_minor >= 0),
            state text NOT NULL DEFAULT 'RESERVED'
                CHECK (state IN ('RESERVED', 'UNKNOWN', 'SETTLED', 'RELEASED')),
            simulated boolean NOT NULL DEFAULT false,
            provider_request_id text,
            usage jsonb,
            unknown_reason text,
            release_evidence text,
            lease_version integer NOT NULL DEFAULT 1 CHECK (lease_version > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            settled_at timestamptz,
            released_at timestamptz,
            last_error text,
            CONSTRAINT reservations_budget_fk
                FOREIGN KEY (tenant_id, run_id)
                REFERENCES model.run_budgets (tenant_id, run_id) ON DELETE CASCADE,
            CONSTRAINT reservations_attempt_tenant_uq UNIQUE (tenant_id, attempt_id),
            CONSTRAINT reservations_input_limit_chk
                CHECK (input_token_limit <= 1000000 AND output_token_limit <= 100000)
        )
        """,
        "CREATE INDEX reservations_run_idx ON model.reservations (tenant_id, run_id, created_at)",
        "CREATE INDEX reservations_state_idx ON model.reservations (tenant_id, state, updated_at)",
        """
        CREATE TABLE model.settlement_receipts (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid NOT NULL,
            attempt_id uuid NOT NULL,
            digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{64}$'),
            input_tokens integer NOT NULL CHECK (input_tokens >= 0),
            cached_read_tokens integer NOT NULL CHECK (cached_read_tokens >= 0),
            output_tokens integer NOT NULL CHECK (output_tokens >= 0),
            amount_minor bigint NOT NULL CHECK (amount_minor >= 0),
            provider_receipt_id text,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT settlement_receipts_attempt_fk
                FOREIGN KEY (tenant_id, attempt_id)
                REFERENCES model.reservations (tenant_id, attempt_id) ON DELETE CASCADE,
            CONSTRAINT settlement_receipts_digest_uq UNIQUE (tenant_id, attempt_id, digest)
        )
        """,
        """
        CREATE TABLE model.reconciliation_conflicts (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid NOT NULL,
            attempt_id uuid NOT NULL,
            kind text NOT NULL CHECK (kind IN ('late_after_release', 'usage_conflict', 'over_limit')),
            detail jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT reconciliation_conflicts_attempt_fk
                FOREIGN KEY (tenant_id, attempt_id)
                REFERENCES model.reservations (tenant_id, attempt_id) ON DELETE CASCADE
        )
        """,
        "ALTER TABLE model.run_budgets ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE model.run_budgets FORCE ROW LEVEL SECURITY",
        "ALTER TABLE model.reservations ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE model.reservations FORCE ROW LEVEL SECURITY",
        "ALTER TABLE model.settlement_receipts ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE model.settlement_receipts FORCE ROW LEVEL SECURITY",
        "ALTER TABLE model.reconciliation_conflicts ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE model.reconciliation_conflicts FORCE ROW LEVEL SECURITY",
        *[
            f"""
            CREATE POLICY {table}_tenant ON model.{table}
                FOR ALL TO cm_app
                USING (tenant_id = iam.current_tenant_id())
                WITH CHECK (tenant_id = iam.current_tenant_id())
            """
            for table in (
                "run_budgets", "reservations", "settlement_receipts",
                "reconciliation_conflicts",
            )
        ],
        "REVOKE ALL ON TABLE model.rate_cards, model.run_budgets, "
        "model.reservations, model.settlement_receipts, "
        "model.reconciliation_conflicts FROM PUBLIC",
        "GRANT SELECT ON model.rate_cards TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON model.run_budgets TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON model.reservations TO cm_app",
        "GRANT SELECT, INSERT ON model.settlement_receipts TO cm_app",
        "GRANT USAGE, SELECT ON SEQUENCE model.settlement_receipts_id_seq TO cm_app",
        "GRANT SELECT, INSERT ON model.reconciliation_conflicts TO cm_app",
        "GRANT USAGE, SELECT ON SEQUENCE model.reconciliation_conflicts_id_seq TO cm_app",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    for statement in (
        "DROP TABLE IF EXISTS model.reconciliation_conflicts",
        "DROP TABLE IF EXISTS model.settlement_receipts",
        "DROP TABLE IF EXISTS model.reservations",
        "DROP TABLE IF EXISTS model.run_budgets",
        "DROP TABLE IF EXISTS model.rate_cards",
        "DROP SCHEMA IF EXISTS model",
    ):
        op.execute(statement)
