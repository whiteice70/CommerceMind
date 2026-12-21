"""Baseline migration: establish Alembic version tracking in commerce schema.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-21
"""
from __future__ import annotations

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # No business tables at M0-02; Alembic records this revision in
    # commerce.alembic_version to prove the migration pipeline on an empty DB.
    pass


def downgrade() -> None:
    pass
