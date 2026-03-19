"""Tests for audit logging."""

import os
import tempfile

import pytest


@pytest.fixture
def db():
    """DB session with seed data."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["RUNROBIN_USE_DB"] = "true"

    from backend.db import reset_engine, init_db, get_db
    from backend.db.seed import seed_defaults
    reset_engine()
    init_db()

    gen = get_db()
    session = next(gen)
    seed_defaults(session)
    try:
        next(gen)
    except StopIteration:
        pass

    gen2 = get_db()
    session2 = next(gen2)
    yield session2
    try:
        next(gen2)
    except StopIteration:
        pass

    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    reset_engine()
    os.unlink(db_path)


def test_log_action_creates_entry(db):
    """Audit log entry is created for an action."""
    from backend.audit import log_action
    from backend.db.models import AuditLog, Organization, User
    org = db.query(Organization).first()
    user = db.query(User).first()

    log_action(db, org.id, user.id, "test_action", "widget", "w-123",
               detail={"key": "value"})

    entries = db.query(AuditLog).filter_by(action="test_action").all()
    assert len(entries) == 1
    assert entries[0].resource_type == "widget"
    assert entries[0].resource_id == "w-123"
    assert entries[0].detail == {"key": "value"}


def test_log_action_never_raises(db):
    """Audit log swallows errors gracefully."""
    from backend.audit import log_action
    # Pass invalid org_id — should not raise
    log_action(db, None, None, "bad_action")
