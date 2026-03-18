"""Tests for database session factory and initialization."""

import os
import tempfile

import pytest


@pytest.fixture
def tmp_db():
    """Create a temporary SQLite database for testing."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["RUNROBIN_USE_DB"] = "true"

    from backend.db import reset_engine
    reset_engine()

    yield db_path

    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    reset_engine()
    os.unlink(db_path)


def test_models_importable():
    """Organization and User models can be imported."""
    from backend.db.models import Base, Organization, User
    assert Organization.__tablename__ == "organizations"
    assert User.__tablename__ == "users"
    assert len(Base.metadata.tables) >= 2


def test_init_db_creates_tables(tmp_db):
    """init_db creates all tables in the database."""
    from backend.db import init_db, _get_engine
    init_db()
    from sqlalchemy import inspect
    tables = inspect(_get_engine()).get_table_names()
    assert "organizations" in tables and "users" in tables


def test_get_db_session(tmp_db):
    """get_db yields a working session and closes it."""
    from backend.db import get_db, init_db
    init_db()
    gen = get_db()
    session = next(gen)
    assert session is not None
    # Session should be usable
    result = session.execute(__import__("sqlalchemy").text("SELECT 1"))
    assert result.scalar() == 1
    # Close the generator
    try:
        next(gen)
    except StopIteration:
        pass


def test_create_organization(tmp_db):
    """Can create and retrieve an Organization."""
    from backend.db import get_db, init_db
    from backend.db.models import Organization
    init_db()

    gen = get_db()
    db = next(gen)
    org = Organization(name="Test Org", slug="test-org")
    db.add(org)
    db.commit()
    db.refresh(org)

    assert org.id is not None
    assert len(org.id) == 36  # UUID format
    assert org.name == "Test Org"
    assert org.slug == "test-org"
    assert org.billing_tier == "free"
    try:
        next(gen)
    except StopIteration:
        pass


def test_create_user_with_org(tmp_db):
    """Can create a User linked to an Organization."""
    from backend.db import get_db, init_db
    from backend.db.models import Organization, User
    init_db()

    gen = get_db()
    db = next(gen)
    org = Organization(name="9Robots", slug="9robots")
    db.add(org)
    db.commit()
    db.refresh(org)

    user = User(
        org_id=org.id,
        email="test@9robots.ai",
        name="Test User",
        role="admin",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    assert user.id is not None
    assert user.org_id == org.id
    assert user.email == "test@9robots.ai"
    assert user.role == "admin"
    assert user.is_active is True

    # Verify relationship
    db.refresh(org)
    assert len(org.users) == 1
    assert org.users[0].email == "test@9robots.ai"
    try:
        next(gen)
    except StopIteration:
        pass


def test_user_to_dict(tmp_db):
    """User.to_dict returns expected fields."""
    from backend.db import get_db, init_db
    from backend.db.models import Organization, User
    init_db()

    gen = get_db()
    db = next(gen)
    org = Organization(name="Dict Org", slug="dict-org")
    db.add(org)
    db.commit()
    db.refresh(org)

    user = User(org_id=org.id, email="t@test.com", name="T", role="tester")
    db.add(user)
    db.commit()
    db.refresh(user)

    d = user.to_dict()
    assert d["email"] == "t@test.com"
    assert d["role"] == "tester"
    assert d["is_active"] is True
    assert "password_hash" not in d  # Should not leak
    try:
        next(gen)
    except StopIteration:
        pass
