"""Tests for Application CRUD API endpoints."""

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


@pytest.fixture
def api_client(db):
    """FastAPI test client with auth token."""
    from starlette.testclient import TestClient
    from backend.main import app
    from backend.auth_local import create_access_token
    from backend.db.models import User

    user = db.query(User).filter_by(email="admin@example.com").first()
    token = create_access_token(user.id, user.org_id, user.email, user.role)
    client = TestClient(app)
    client.headers["Authorization"] = f"Bearer {token}"
    return client


def test_api_create_and_list(api_client):
    """API: create app then list it."""
    resp = api_client.post("/applications", json={"name": "TestApp", "url": "https://test.com"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["name"] == "TestApp"
    app_id = data["id"]
    resp = api_client.get("/applications")
    assert resp.status_code == 200
    apps = resp.json()["applications"]
    assert any(a["id"] == app_id for a in apps)


def test_api_get_and_update(api_client):
    """API: get and update a single app."""
    resp = api_client.post("/applications", json={"name": "GetMe"})
    app_id = resp.json()["id"]
    resp = api_client.get(f"/applications/{app_id}")
    assert resp.status_code == 200
    assert resp.json()["name"] == "GetMe"
    resp = api_client.put(f"/applications/{app_id}", json={"name": "Updated"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "Updated"


def test_api_list_includes_stats(api_client):
    """API: list apps includes test_case_count and document_count."""
    resp = api_client.post("/applications", json={"name": "StatsApp"})
    assert resp.status_code == 200
    resp = api_client.get("/applications")
    apps = resp.json()["applications"]
    stats_app = next(a for a in apps if a["name"] == "StatsApp")
    assert "test_case_count" in stats_app
    assert "document_count" in stats_app
    assert stats_app["test_case_count"] == 0
    assert stats_app["document_count"] == 0


def test_api_delete(api_client):
    """API: delete returns success, app disappears from list."""
    resp = api_client.post("/applications", json={"name": "DeleteMe"})
    app_id = resp.json()["id"]
    resp = api_client.delete(f"/applications/{app_id}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True
    resp = api_client.get(f"/applications/{app_id}")
    assert resp.status_code == 404
