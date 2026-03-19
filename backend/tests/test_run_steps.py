"""Tests for RunStep persistence and retrieval."""

import os
import tempfile

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def db_client():
    """TestClient with DB mode active and real auth."""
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
    import backend.auth_local
    backend.auth_local.JWT_SECRET = "dev-secret-change-in-prod"
    reset_engine()
    os.unlink(db_path)


def test_run_step_persist_and_retrieve(db_client):
    """RunStep records are created and retrievable via API."""
    from backend.db import get_db
    from backend.db.models import Organization, User, Run, RunStep

    db = next(get_db())
    try:
        org = db.query(Organization).first()
        user = db.query(User).first()

        # Create a run directly in DB
        run = Run(
            id="test-run-001", org_id=org.id, app_id=None,
            triggered_by=user.id, trigger_type="manual", status="completed",
        )
        db.add(run)
        db.commit()

        # Add step records
        for i in range(3):
            rs = RunStep(
                run_id="test-run-001", step_order=i + 1,
                action_type="click", status="passed",
                action_detail={"target": f"button-{i}"},
                result={"status": "passed"},
            )
            db.add(rs)
        db.commit()
    finally:
        db.close()

    # Retrieve via API
    resp = db_client.get("/runs/test-run-001/steps")
    assert resp.status_code == 200
    steps = resp.json()["steps"]
    assert len(steps) == 3
    assert steps[0]["step_order"] == 1
    assert steps[2]["step_order"] == 3
    assert steps[0]["action_type"] == "click"


def test_run_steps_empty_for_unknown_run(db_client):
    """GET /runs/{id}/steps returns empty list for unknown run."""
    resp = db_client.get("/runs/nonexistent-run/steps")
    assert resp.status_code == 200
    assert resp.json()["steps"] == []
