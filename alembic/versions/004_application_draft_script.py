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
    # REQ-606 prerequisite: older create_all startups stamped at 003 even when these
    # columns already existed. Preserve them and apply only missing parts, so 005 runs.
    columns = {c["name"]: c for c in sa.inspect(op.get_bind()).get_columns("applications")}
    for name, kind in (("draft_script", sa.Text()), ("draft_title", sa.String(255)),
                       ("draft_updated_at", sa.DateTime())):
        if name in columns:
            if not isinstance(columns[name]["type"], type(kind)):
                raise RuntimeError("Unexpected existing type for applications." + name)
        else:
            op.add_column("applications", sa.Column(name, kind, nullable=True))


def downgrade():
    op.drop_column("applications", "draft_updated_at")
    op.drop_column("applications", "draft_title")
    op.drop_column("applications", "draft_script")
