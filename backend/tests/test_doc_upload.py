"""Tests for application document upload/list/delete."""

import os
import tempfile

import pytest


@pytest.fixture
def db():
    """DB session with seed data for document tests."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["RUNROBIN_USE_DB"] = "true"
    os.environ["RUNROBIN_DEV_MODE"] = "true"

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
    os.environ.pop("RUNROBIN_DEV_MODE", None)
    reset_engine()
    os.unlink(db_path)


def test_upload_list_delete_document(db):
    """Upload, list, and delete a document for an application."""
    from backend.applications import (
        create_application, upload_document, list_documents, delete_document,
    )
    from backend.db.models import Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "DocTest", "https://test.com")

    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["RUNROBIN_UPLOAD_DIR"] = tmpdir
        doc = upload_document(db, org.id, app.id, "requirements", "req.txt", b"Test content")
        assert doc is not None
        assert doc.filename == "req.txt"
        assert doc.doc_type == "requirements"
        assert doc.file_size_bytes == len(b"Test content")

        docs = list_documents(db, org.id, app.id)
        assert len(docs) == 1
        assert docs[0].id == doc.id

        deleted = delete_document(db, org.id, app.id, doc.id)
        assert deleted is True
        assert len(list_documents(db, org.id, app.id)) == 0
        os.environ.pop("RUNROBIN_UPLOAD_DIR", None)


def test_upload_path_traversal_blocked(db):
    """Filenames with path traversal are sanitized to basename only."""
    from backend.applications import create_application, upload_document
    from backend.db.models import Organization
    org = db.query(Organization).first()
    app = create_application(db, org.id, "TraversalTest", "https://test.com")

    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ["RUNROBIN_UPLOAD_DIR"] = tmpdir
        doc = upload_document(
            db, org.id, app.id, "requirements",
            "../../etc/cron.d/evil.txt", b"malicious",
        )
        assert doc is not None
        assert doc.filename == "evil.txt"  # basename only, no traversal
        # Path must not contain traversal components
        assert ".." not in doc.gcs_uri
        assert "etc/cron" not in doc.gcs_uri
        os.environ.pop("RUNROBIN_UPLOAD_DIR", None)


def test_upload_to_nonexistent_app(db):
    """Upload to a nonexistent app returns None."""
    from backend.applications import upload_document
    from backend.db.models import Organization
    org = db.query(Organization).first()
    doc = upload_document(db, org.id, "fake-app-id", "req", "f.txt", b"data")
    assert doc is None
