"""REQ-606: stable application/default folders for new test cases."""
from datetime import datetime, timezone
import uuid

from sqlalchemy import select


def default_folder_id(connection, org_id, app_id=None):
    """Get/create the organization's default folder without racing another case insert."""
    from backend.db.models import Application
    key, name = "unfiled", "Unfiled"
    if app_id:
        name = connection.execute(select(Application.name).where(
            Application.id == app_id, Application.org_id == org_id)).scalar_one_or_none()
        if name is None:
            raise ValueError("Application not found in the test case's organization")
        key = "application:" + app_id
    return ensure_folder(connection, org_id, key, name)


def ensure_folder(connection, org_id, key, name):
    """Create an internal named default/group once under concurrent writers."""
    from backend.db.models import TestFolder
    table = TestFolder.__table__
    lookup = select(table.c.id).where(table.c.org_id == org_id, table.c.default_key == key)
    existing = connection.execute(lookup).scalar_one_or_none()
    if existing:
        return existing
    if connection.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    elif connection.dialect.name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert
    else:
        raise RuntimeError("Folder defaults support PostgreSQL and SQLite only")
    statement = insert(table).values(id=str(uuid.uuid4()), org_id=org_id, name=name,
                                    default_key=key, created_at=datetime.now(timezone.utc))
    connection.execute(statement.on_conflict_do_nothing(index_elements=["org_id", "default_key"]))
    return connection.execute(lookup).scalar_one()


def case_folder_default(context):
    values = context.get_current_parameters()
    return default_folder_id(context.connection, values["org_id"], values.get("app_id"))
