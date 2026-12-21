"""Catalog products and inventory with forced tenant RLS.

Revision ID: 0005_catalog_products
Revises: 0004_agent_turns
Create Date: 2026-12-21
"""
from __future__ import annotations

from alembic import op

revision = "0005_catalog_products"
down_revision = "0004_agent_turns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    statements = [
        "CREATE SCHEMA IF NOT EXISTS catalog",
        "REVOKE ALL ON SCHEMA catalog FROM PUBLIC",
        "GRANT USAGE ON SCHEMA catalog TO cm_app",
        # Products are tenant-owned; sku_id is only unique inside one store.
        """
        CREATE TABLE catalog.products (
            tenant_id uuid NOT NULL REFERENCES iam.tenants(id) ON DELETE CASCADE,
            sku_id text NOT NULL,
            title text NOT NULL,
            category text NOT NULL,
            price_minor integer NOT NULL,
            currency text NOT NULL DEFAULT 'CNY',
            memory_gb integer,
            attributes jsonb NOT NULL DEFAULT '{}'::jsonb,
            status text NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'inactive')),
            version integer NOT NULL DEFAULT 1 CHECK (version > 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, sku_id),
            CONSTRAINT products_sku_format_chk
                CHECK (sku_id ~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
            CONSTRAINT products_title_len_chk
                CHECK (char_length(title) BETWEEN 1 AND 200),
            CONSTRAINT products_category_format_chk
                CHECK (category ~ '^[a-z][a-z0-9_-]{1,31}$'),
            CONSTRAINT products_price_minor_chk
                CHECK (price_minor > 0),
            CONSTRAINT products_currency_format_chk
                CHECK (currency ~ '^[A-Z]{3}$'),
            CONSTRAINT products_memory_gb_chk
                CHECK (memory_gb IS NULL OR memory_gb >= 0),
            CONSTRAINT products_attributes_object_chk
                CHECK (jsonb_typeof(attributes) = 'object')
        )
        """,
        "CREATE INDEX products_tenant_browse_idx "
        "ON catalog.products (tenant_id, status, category, price_minor, sku_id)",
        "CREATE INDEX products_tenant_memory_idx "
        "ON catalog.products (tenant_id, status, memory_gb, price_minor)",
        # Inventory is separate so stock changes are versioned with the product.
        """
        CREATE TABLE catalog.inventory (
            tenant_id uuid NOT NULL,
            sku_id text NOT NULL,
            stock_qty integer NOT NULL DEFAULT 0 CHECK (stock_qty >= 0),
            updated_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, sku_id),
            CONSTRAINT inventory_product_fk
                FOREIGN KEY (tenant_id, sku_id)
                REFERENCES catalog.products (tenant_id, sku_id) ON DELETE CASCADE
        )
        """,
        "ALTER TABLE catalog.products ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE catalog.products FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON catalog.products
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        "ALTER TABLE catalog.inventory ENABLE ROW LEVEL SECURITY",
        "ALTER TABLE catalog.inventory FORCE ROW LEVEL SECURITY",
        """
        CREATE POLICY tenant_isolation ON catalog.inventory
            FOR ALL
            USING (tenant_id = iam.current_tenant_id())
            WITH CHECK (tenant_id = iam.current_tenant_id())
        """,
        "GRANT SELECT, INSERT, UPDATE ON TABLE catalog.products TO cm_app",
        "GRANT SELECT, INSERT, UPDATE ON TABLE catalog.inventory TO cm_app",
        "REVOKE DELETE ON TABLE catalog.products FROM cm_app",
        "REVOKE DELETE ON TABLE catalog.inventory FROM cm_app",
    ]
    for statement in statements:
        op.execute(statement)


def downgrade() -> None:
    statements = [
        "DROP TABLE IF EXISTS catalog.inventory",
        "DROP TABLE IF EXISTS catalog.products",
        "DROP SCHEMA IF EXISTS catalog",
    ]
    for statement in statements:
        op.execute(statement)
