"""Tests for auth middleware — get_current_user dependency."""

import os
import tempfile

import pytest


def test_dev_mode_returns_mock_user():
    """In dev mode, get_current_user returns a mock admin."""
    os.environ["RUNROBIN_DEV_MODE"] = "true"
    os.environ.pop("RUNROBIN_USE_DB", None)
    try:
        from backend.auth_local import get_current_user
        user = get_current_user(authorization=None)
        assert user.id == "dev-user"
        assert user.role == "admin"
    finally:
        os.environ.pop("RUNROBIN_DEV_MODE", None)


def test_no_db_returns_mock_user():
    """Without DB mode, get_current_user returns mock user."""
    os.environ.pop("RUNROBIN_USE_DB", None)
    os.environ.pop("RUNROBIN_DEV_MODE", None)
    from backend.auth_local import get_current_user
    user = get_current_user(authorization=None)
    assert user.id == "dev-user"


@pytest.fixture
def db_env():
    """Set up DB environment for auth tests."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["RUNROBIN_USE_DB"] = "true"
    os.environ.pop("RUNROBIN_DEV_MODE", None)

    from backend.db import reset_engine, init_db, get_db
    from backend.db.seed import seed_defaults
    reset_engine()
    init_db()

    gen = get_db()
    db = next(gen)
    seed_defaults(db)
    try:
        next(gen)
    except StopIteration:
        pass

    yield db_path

    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    reset_engine()
    os.unlink(db_path)


def test_valid_token_returns_user(db_env):
    """Valid JWT returns the actual user from DB."""
    from backend.auth_local import create_access_token, get_current_user
    from backend.db import get_db
    from backend.db.models import User

    gen = get_db()
    db = next(gen)
    user = db.query(User).filter_by(email="admin@example.com").first()
    try:
        next(gen)
    except StopIteration:
        pass

    token = create_access_token(user.id, user.org_id, user.email, user.role)
    result = get_current_user(authorization=f"Bearer {token}")
    assert result.email == "admin@example.com"
    assert result.role == "admin"


def test_missing_auth_raises_401(db_env):
    """Missing authorization in DB mode raises 401."""
    from fastapi import HTTPException
    from backend.auth_local import get_current_user
    with pytest.raises(HTTPException) as exc:
        get_current_user(authorization=None)
    assert exc.value.status_code == 401


def test_invalid_token_raises_401(db_env):
    """Invalid token in DB mode raises 401."""
    from fastapi import HTTPException
    from backend.auth_local import get_current_user
    with pytest.raises(HTTPException) as exc:
        get_current_user(authorization="Bearer garbage.token.here")
    assert exc.value.status_code == 401


def test_queries_create_audit(db_env):
    """Audit entry can be created via queries helper."""
    from backend.db import get_db
    from backend.db.queries import create_audit_entry, get_user_by_email

    gen = get_db()
    db = next(gen)
    user = get_user_by_email(db, "admin@example.com")
    assert user is not None

    entry = create_audit_entry(
        db, org_id=user.org_id, user_id=user.id,
        action="test_action", resource_type="test",
        detail={"key": "value"},
    )
    assert entry.id is not None
    assert entry.action == "test_action"
    try:
        next(gen)
    except StopIteration:
        pass
