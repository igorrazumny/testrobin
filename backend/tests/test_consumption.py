"""Tests for consumption logging and GET /consumption endpoint."""

import os
import tempfile

import pytest


@pytest.fixture
def db_client():
    """TestClient with DB mode active."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = f.name
    os.environ["DATABASE_URL"] = f"sqlite:///{db_path}"
    os.environ["RUNROBIN_USE_DB"] = "true"
    os.environ["RUNROBIN_DEV_MODE"] = "false"
    os.environ["RUNROBIN_JWT_SECRET"] = "test-secret"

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

    from backend.main import app
    from starlette.testclient import TestClient
    client = TestClient(app)

    from backend.db.seed import DEFAULT_EMAIL, DEFAULT_PASSWORD
    resp = client.post("/auth/login", json={
        "email": DEFAULT_EMAIL, "password": DEFAULT_PASSWORD,
    })
    token = resp.json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"

    yield client

    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    os.environ.pop("RUNROBIN_DEV_MODE", None)
    os.environ.pop("RUNROBIN_JWT_SECRET", None)
    import backend.auth_local
    backend.auth_local.JWT_SECRET = "dev-secret-change-in-prod"
    reset_engine()
    os.unlink(db_path)


def test_log_consumption_and_get(db_client):
    """log_consumption writes entry, GET /consumption reads it."""
    from backend.audit import log_consumption
    from backend.db.models import Organization
    from backend.db import get_db

    db = next(get_db())
    org = db.query(Organization).first()
    db.close()

    log_consumption("compile", "gemini-2.5-flash", 500, cost_usd=0.01,
                    org_id=org.id)
    log_consumption("generate", "gemini-2.5-flash", 1200, cost_usd=0.03,
                    org_id=org.id)

    resp = db_client.get("/consumption?days=1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_calls"] == 2
    assert data["total_tokens"] == 1700
    assert data["total_cost_usd"] == 0.04
    assert "compile" in data["by_type"]
    assert "generate" in data["by_type"]
    assert data["by_type"]["compile"]["count"] == 1
    assert data["by_type"]["generate"]["tokens"] == 1200


def test_consumption_empty(db_client):
    """GET /consumption with no logs returns zeros."""
    resp = db_client.get("/consumption?days=1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_calls"] == 0
    assert data["total_tokens"] == 0
