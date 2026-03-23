"""Tests for Application CRUD — backend logic."""

import os
import tempfile

import pytest


@pytest.fixture
def db():
    """Provide a fresh DB session with seed data."""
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
    session = next(gen)
    seed_defaults(session)
    yield session

    try:
        next(gen)
    except StopIteration:
        pass
    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    reset_engine()
    os.unlink(db_path)


def test_create_application(db):
    """Create and retrieve an application."""
    from backend.applications import create_application, get_application
    from backend.db.models import Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "PKM", "https://pkm.example.com", "Process Knowledge Management")
    assert app.id is not None
    assert app.name == "PKM"
    assert app.url == "https://pkm.example.com"
    fetched = get_application(db, org.id, app.id)
    assert fetched.id == app.id


def test_list_applications(db):
    """List returns only active apps for the org."""
    from backend.applications import create_application, list_applications, delete_application
    from backend.db.models import Organization
    org = db.query(Organization).first()
    create_application(db, org.id, "App1")
    create_application(db, org.id, "App2")
    app3 = create_application(db, org.id, "App3")
    delete_application(db, org.id, app3.id)
    apps = list_applications(db, org.id)
    assert len(apps) == 2
    assert {a.name for a in apps} == {"App1", "App2"}


def test_update_application(db):
    """Update application fields."""
    from backend.applications import create_application, update_application
    from backend.db.models import Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "Old Name")
    updated = update_application(db, org.id, app.id, name="New Name", url="https://new.url")
    assert updated.name == "New Name"
    assert updated.url == "https://new.url"


def test_org_scoping(db):
    """Application CRUD is scoped to the user's org."""
    from backend.applications import create_application, get_application
    from backend.db.models import Organization
    org1 = db.query(Organization).first()
    other_org = Organization(name="Other", slug="other-org")
    db.add(other_org)
    db.commit()
    db.refresh(other_org)
    app = create_application(db, org1.id, "Secret App")
    assert get_application(db, other_org.id, app.id) is None
    assert get_application(db, org1.id, app.id) is not None


def test_delete_is_soft(db):
    """Delete sets is_active=False, doesn't remove the row."""
    from backend.applications import create_application, delete_application
    from backend.db.models import Application, Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "ToDelete")
    delete_application(db, org.id, app.id)
    row = db.query(Application).filter_by(id=app.id).first()
    assert row is not None
    assert row.is_active is False


# --- REQ-002: Context compilation tests ---


def test_extract_text_plain(tmp_path):
    """Extract text from a plain text file."""
    from backend.applications import _extract_text
    f = tmp_path / "readme.txt"
    f.write_text("This is a test application.\nIt has two lines.")
    result = _extract_text(str(f), "readme.txt")
    assert "test application" in result
    assert "two lines" in result


def test_extract_text_missing_file():
    """Extract text returns empty for missing files."""
    from backend.applications import _extract_text
    result = _extract_text("/nonexistent/file.txt", "file.txt")
    assert result == ""


def test_compile_context_no_docs(db):
    """Compile context with no documents returns empty string."""
    from backend.applications import create_application, compile_context
    from backend.db.models import Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "EmptyApp", "https://empty.app")
    result = compile_context(db, org.id, app.id)
    assert result == ""
    # Verify saved to DB
    db.refresh(app)
    assert app.compiled_context == ""


def test_compile_context_with_docs(db, tmp_path):
    """Compile context reads docs and calls LLM."""
    from unittest.mock import patch
    from backend.applications import (
        create_application, upload_document, compile_context, UPLOAD_ROOT)
    from backend.db.models import Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "PKM", "https://pkm.example.com",
                             "Process Knowledge Manager")

    # Override upload dir to temp
    with patch("backend.applications.UPLOAD_ROOT", str(tmp_path)):
        upload_document(db, org.id, app.id, "requirements",
                        "reqs.txt", b"System has login page with email and password fields.")

    llm_response = "APPLICATION OVERVIEW\nPKM is a process knowledge manager with login."
    with patch("backend.grounding._call_chat", return_value=llm_response) as mock_chat:
        result = compile_context(db, org.id, app.id)

    assert "PKM" in result
    assert "pkm.example.com" in result
    assert "process knowledge manager with login" in result
    assert mock_chat.called
    # Prompt should contain the doc text
    prompt_arg = mock_chat.call_args[0][0]
    assert "login page" in prompt_arg

    # Verify saved to DB
    db.refresh(app)
    assert app.compiled_context == result


def test_compile_context_wrong_app(db):
    """Compile context returns None for nonexistent app."""
    from backend.applications import compile_context
    from backend.db.models import Organization
    org = db.query(Organization).first()
    result = compile_context(db, org.id, "nonexistent-id")
    assert result is None
