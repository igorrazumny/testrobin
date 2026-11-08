"""REQ-606: nested folders and existing-case backfill; safe after create_all.

Revision ID: 005
Revises: 004
"""
from datetime import datetime, timezone
import uuid

from alembic import op
import sqlalchemy as sa

revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if "test_folders" not in inspector.get_table_names():
        op.create_table(
            "test_folders",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
            sa.Column("parent_id", sa.String(36), sa.ForeignKey("test_folders.id")),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("default_key", sa.String(100)),
            sa.Column("created_at", sa.DateTime()),
            sa.UniqueConstraint("org_id", "default_key", name="uq_folder_default"),
        )
    if "folder_id" not in {c["name"] for c in inspector.get_columns("test_cases")}:
        # A nullable additive column avoids rebuilding old SQLite tables referenced by runs.
        # Backfill below assigns every old case; the ORM default assigns every new case.
        if connection.dialect.name == "sqlite":
            # SQLite supports a nullable REFERENCES column inline, not ALTER ADD CONSTRAINT.
            op.execute("ALTER TABLE test_cases ADD COLUMN folder_id VARCHAR(36) REFERENCES test_folders(id)")
        else:
            op.add_column("test_cases", sa.Column("folder_id", sa.String(36),
                          sa.ForeignKey("test_folders.id", name="fk_case_folder")))
    metadata = sa.MetaData()
    cases = sa.Table("test_cases", metadata, autoload_with=connection)
    folders = sa.Table("test_folders", metadata, autoload_with=connection)
    apps = sa.Table("applications", metadata, autoload_with=connection)
    for case in connection.execute(sa.select(cases).where(cases.c.folder_id.is_(None))).mappings():
        key, name = "unfiled", "Unfiled"
        if case["app_id"]:
            name = connection.execute(sa.select(apps.c.name).where(
                apps.c.id == case["app_id"], apps.c.org_id == case["org_id"])).scalar_one_or_none()
            if name is None:
                raise RuntimeError("Cannot assign a folder: case/application organization mismatch")
            key = "application:" + case["app_id"]
        folder = connection.execute(sa.select(folders.c.id).where(
            folders.c.org_id == case["org_id"], folders.c.default_key == key)).scalar_one_or_none()
        if folder is None:
            folder = str(uuid.uuid4())
            connection.execute(folders.insert().values(id=folder, org_id=case["org_id"],
                name=name, default_key=key, created_at=datetime.now(timezone.utc)))
        connection.execute(cases.update().where(cases.c.id == case["id"]).values(folder_id=folder))


def downgrade():
    # Removing folders is an explicit schema downgrade, never a startup operation.
    with op.batch_alter_table("test_cases") as batch:
        batch.drop_column("folder_id")
    op.drop_table("test_folders")
