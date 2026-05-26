"""applications.draft_script — REQ-449 DB-backed Script Editor persistence.

Revision ID: 004
Revises: 003
Create Date: 2026-05-26
"""
from alembic import op
import sqlalchemy as sa

revision = "004"
down_revision = "003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("applications", sa.Column("draft_script", sa.Text(), nullable=True))
    op.add_column("applications", sa.Column("draft_title", sa.String(255), nullable=True))
    op.add_column("applications", sa.Column("draft_updated_at", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("applications", "draft_updated_at")
    op.drop_column("applications", "draft_title")
    op.drop_column("applications", "draft_script")
