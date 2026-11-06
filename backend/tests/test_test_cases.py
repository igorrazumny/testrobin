"""Tests for test case CRUD endpoints."""

import os
import tempfile
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


def _mock_compile(steps):
    """Mock compile_steps to return LLM-like output without API."""
    return [
        {"step_number": s.get("step_number", i + 1), "intent": s.get("description", ""),
         "action_type": "click", "target": "element", "value": None,
         "expected_result": s.get("expected_result", ""), "test_data": None}
        for i, s in enumerate(steps)
    ]


@pytest.fixture(autouse=True)
def mock_compiler():
    with patch("backend.main.compile_steps", side_effect=_mock_compile):
        yield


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
    client = TestClient(app)

    # Login to get token
    from backend.db.seed import DEFAULT_EMAIL, DEFAULT_PASSWORD
    resp = client.post("/auth/login", json={
        "email": DEFAULT_EMAIL,
        "password": DEFAULT_PASSWORD,
    })
    token = resp.json()["token"]
    client.headers["Authorization"] = f"Bearer {token}"

    yield client

    os.environ.pop("DATABASE_URL", None)
    os.environ.pop("RUNROBIN_USE_DB", None)
    os.environ.pop("RUNROBIN_DEV_MODE", None)
    os.environ.pop("RUNROBIN_JWT_SECRET", None)
    # Reset JWT_SECRET module-level cache
    import backend.auth_local
    backend.auth_local.JWT_SECRET = "dev-secret-change-in-prod"
    reset_engine()
    os.unlink(db_path)


def test_test_case_crud(db_client):
    """Create app, compile test case, list, get, delete."""
    # Create app
    resp = db_client.post("/applications", json={
        "name": "TC Test App", "url": "https://example.com",
    })
    assert resp.status_code == 200
    app_id = resp.json()["id"]

    # Compile steps with app_id to persist test case
    resp = db_client.post("/test-cases/compile-steps", json={
        "steps": [{"step_number": 1, "description": "Click login", "expected_result": "Login page shown"}],
        "app_id": app_id,
        "title": "Login Test",
    })
    assert resp.status_code == 200
    tc_id = resp.json()["test_case_id"]
    assert tc_id

    # List test cases for app
    resp = db_client.get(f"/applications/{app_id}/test-cases")
    assert resp.status_code == 200
    cases = resp.json()["test_cases"]
    assert len(cases) == 1
    assert cases[0]["title"] == "Login Test"

    # Get single test case
    resp = db_client.get(f"/test-cases/{tc_id}")
    assert resp.status_code == 200
    assert resp.json()["id"] == tc_id

    # Delete test case
    resp = db_client.delete(f"/test-cases/{tc_id}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    # Verify deleted
    resp = db_client.get(f"/test-cases/{tc_id}")
    assert resp.status_code == 404


def test_test_case_not_found(db_client):
    """Get non-existent test case returns 404."""
    resp = db_client.get("/test-cases/nonexistent-id")
    assert resp.status_code == 404


def _create_test_case(db_client):
    """Helper: create app + test case, return (app_id, tc_id)."""
    resp = db_client.post("/applications", json={
        "name": "Edit Test App", "url": "https://example.com",
    })
    app_id = resp.json()["id"]
    resp = db_client.post("/test-cases/compile-steps", json={
        "steps": [{"step_number": 1, "description": "Click login", "expected_result": "Page shown"}],
        "app_id": app_id, "title": "Original Title",
    })
    return app_id, resp.json()["test_case_id"]


def test_update_test_case_title(db_client):
    """Update test case title bumps version."""
    _, tc_id = _create_test_case(db_client)
    resp = db_client.put(f"/test-cases/{tc_id}", json={"title": "Updated Title"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["title"] == "Updated Title"
    assert data["version"] == 2


def test_update_test_case_steps_recompile(db_client):
    """Update steps with recompile=true recompiles and sets status."""
    _, tc_id = _create_test_case(db_client)
    new_steps = [{"step_number": 1, "description": "Navigate to dashboard", "expected_result": "Dashboard visible"}]
    resp = db_client.put(f"/test-cases/{tc_id}", json={
        "steps": new_steps, "recompile": True,
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["steps"] == new_steps
    assert data["status"] == "compiled"
    assert data["compiled_actions"] is not None
    assert data["version"] == 2


def test_update_test_case_not_found(db_client):
    """Update non-existent test case returns 404."""
    resp = db_client.put("/test-cases/fake-id", json={"title": "Nope"})
    assert resp.status_code == 404


def test_batch_run_no_session(db_client):
    """Batch run with disconnected session returns error."""
    _, tc_id = _create_test_case(db_client)
    resp = db_client.post("/runs/start-batch", json={
        "session_id": "nonexistent", "test_case_ids": [tc_id],
    })
    assert resp.status_code == 200
    assert "error" in resp.json()


def test_batch_run_empty_ids(db_client):
    """Batch run with empty test_case_ids returns error."""
    from backend.main import active_connections
    active_connections["test-empty"] = True
    try:
        resp = db_client.post("/runs/start-batch", json={
            "session_id": "test-empty", "test_case_ids": [],
        })
        assert resp.status_code == 200
        assert resp.json()["error"] == "No test cases specified"
    finally:
        active_connections.pop("test-empty", None)


def test_batch_run_unknown_test_cases(db_client):
    """Batch run with nonexistent test case IDs returns 404."""
    from backend import browser_sessions
    from backend.auth_local import decode_access_token
    from backend.main import active_connections
    # Temporarily add a fake session, registered by the caller's organization (REQ-597 clause 1)
    active_connections["test-session"] = True
    token = db_client.headers["Authorization"][len("Bearer "):]
    browser_sessions.owners["test-session"] = decode_access_token(token)["org_id"]
    try:
        resp = db_client.post("/runs/start-batch", json={
            "session_id": "test-session", "test_case_ids": ["fake-id-1"],
        })
        assert resp.status_code == 404
    finally:
        active_connections.pop("test-session", None)
        browser_sessions.owners.pop("test-session", None)
