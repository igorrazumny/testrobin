"""Tests for TR-904: run history list endpoint."""

from fastapi.testclient import TestClient

from backend.main import app
from backend.orchestrator import ExecutionRun, RunStatus, active_runs


def test_list_runs_empty():
    """GET /runs returns empty list when no runs exist."""
    saved = dict(active_runs)
    active_runs.clear()
    try:
        client = TestClient(app)
        r = client.get("/runs")
        assert r.status_code == 200
        data = r.json()
        assert data["runs"] == []
    finally:
        active_runs.update(saved)


def test_list_runs_with_data():
    """GET /runs returns runs sorted by started_at descending."""
    saved = dict(active_runs)
    active_runs.clear()
    try:
        run1 = ExecutionRun("r-hist-1", "s1", [{"step_number": 1}])
        run1.started_at = 1000.0
        run2 = ExecutionRun("r-hist-2", "s2", [{"step_number": 1}, {"step_number": 2}])
        run2.started_at = 2000.0
        run2.status = RunStatus.COMPLETED
        active_runs["r-hist-1"] = run1
        active_runs["r-hist-2"] = run2

        client = TestClient(app)
        r = client.get("/runs")
        assert r.status_code == 200
        data = r.json()
        assert len(data["runs"]) == 2
        # Most recent first
        assert data["runs"][0]["run_id"] == "r-hist-2"
        assert data["runs"][0]["status"] == "completed"
        assert data["runs"][0]["total_steps"] == 2
        assert data["runs"][1]["run_id"] == "r-hist-1"
        assert data["runs"][1]["status"] == "pending"
        assert "summary" in data["runs"][0]
    finally:
        active_runs.clear()
        active_runs.update(saved)
