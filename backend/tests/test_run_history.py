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
        run1 = ExecutionRun("r-hist-1", "s1", [{"step_number": 1}], org_id="dev-org")
        run1.started_at = 1000.0
        run2 = ExecutionRun("r-hist-2", "s2", [{"step_number": 1}, {"step_number": 2}], org_id="dev-org")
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


def test_list_runs_filter_by_app_id():
    """GET /runs?app_id=X returns only runs for that app."""
    saved = dict(active_runs)
    active_runs.clear()
    try:
        run1 = ExecutionRun("r-app-1", "s1", [{"step_number": 1}], app_id="app-A", title="Test A", org_id="dev-org")
        run1.started_at = 1000.0
        run2 = ExecutionRun("r-app-2", "s2", [{"step_number": 1}], app_id="app-B", title="Test B", org_id="dev-org")
        run2.started_at = 2000.0
        run3 = ExecutionRun("r-app-3", "s3", [{"step_number": 1}], app_id="app-A", title="Test A2", org_id="dev-org")
        run3.started_at = 3000.0
        active_runs["r-app-1"] = run1
        active_runs["r-app-2"] = run2
        active_runs["r-app-3"] = run3

        client = TestClient(app)
        r = client.get("/runs?app_id=app-A")
        assert r.status_code == 200
        data = r.json()
        assert len(data["runs"]) == 2
        ids = {run["run_id"] for run in data["runs"]}
        assert ids == {"r-app-1", "r-app-3"}
        # All returned runs have the correct app_id
        for run in data["runs"]:
            assert run["app_id"] == "app-A"
            assert run["title"] != ""
    finally:
        active_runs.clear()
        active_runs.update(saved)


def test_list_runs_no_filter_returns_all():
    """GET /runs without app_id returns all runs regardless of app_id."""
    saved = dict(active_runs)
    active_runs.clear()
    try:
        run1 = ExecutionRun("r-all-1", "s1", [{"step_number": 1}], app_id="app-X", org_id="dev-org")
        run1.started_at = 1000.0
        run2 = ExecutionRun("r-all-2", "s2", [{"step_number": 1}], app_id="app-Y", org_id="dev-org")
        run2.started_at = 2000.0
        active_runs["r-all-1"] = run1
        active_runs["r-all-2"] = run2

        client = TestClient(app)
        r = client.get("/runs")
        assert r.status_code == 200
        data = r.json()
        assert len(data["runs"]) == 2
    finally:
        active_runs.clear()
        active_runs.update(saved)


def test_list_runs_org_id_isolation():
    """Runs with wrong or missing org_id are NOT returned."""
    saved = dict(active_runs)
    active_runs.clear()
    try:
        # dev-org run — should be visible
        run1 = ExecutionRun("r-org-1", "s1", [{"step_number": 1}], org_id="dev-org")
        run1.started_at = 1000.0
        # other-org run — should NOT be visible
        run2 = ExecutionRun("r-org-2", "s2", [{"step_number": 1}], org_id="other-org")
        run2.started_at = 2000.0
        # no org_id — should NOT be visible (was the bug: leaked to all users)
        run3 = ExecutionRun("r-org-3", "s3", [{"step_number": 1}])
        run3.started_at = 3000.0
        active_runs["r-org-1"] = run1
        active_runs["r-org-2"] = run2
        active_runs["r-org-3"] = run3

        client = TestClient(app)
        r = client.get("/runs")
        assert r.status_code == 200
        data = r.json()
        ids = {run["run_id"] for run in data["runs"]}
        assert ids == {"r-org-1"}  # only dev-org visible
    finally:
        active_runs.clear()
        active_runs.update(saved)
