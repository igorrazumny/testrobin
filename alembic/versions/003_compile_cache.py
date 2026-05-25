"""compile_cache table — REQ-438 script + compile cache.

Revision ID: 003
Revises: 002
Create Date: 2026-05-25
"""
from alembic import op
import sqlalchemy as sa

revision = "003"
down_revision = "002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "compile_cache",
        sa.Column("script_hash", sa.String(64), nullable=False),
        sa.Column("compile_model", sa.String(255), nullable=False),
        sa.Column("compiled_json", sa.JSON(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.PrimaryKeyConstraint("script_hash", "compile_model"),
    )


def downgrade():
    op.drop_table("compile_cache")
