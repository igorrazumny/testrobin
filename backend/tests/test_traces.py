"""Tests for execution trace collection (TR-603)."""

import json
import os
import tempfile
from unittest.mock import patch

from backend.traces import (
    _build_trace_record,
    _calc_duration,
    _extract_action_type,
    export_traces,
    get_trace,
    save_trace,
    trace_stats,
)


def _sample_run_dict(run_id="run-001", status="completed"):
    return {
        "run_id": run_id,
        "session_id": "session-abc",
        "status": status,
        "total_steps": 2,
        "started_at": 1000.0,
        "finished_at": 1010.0,
        "results": [
            {
                "step_number": 1,
                "status": "passed",
                "action_sent": {"action_type": "click", "target": "Save button", "value": None},
                "result_data": {"status": "done"},
                "started_at": 1000.0,
                "finished_at": 1002.5,
                "retries": 0,
                "error": None,
            },
            {
                "step_number": 2,
                "status": "failed",
                "action_sent": {"action_type": "type", "target": "Material ID", "value": "MAT-001"},
                "result_data": {"status": "error", "error": "element_not_found"},
                "started_at": 1003.0,
                "finished_at": 1008.0,
                "retries": 2,
                "error": "element_not_found",
            },
        ],
        "summary": {"passed": 1, "failed": 1, "skipped": 0, "errors": 0, "total": 2},
    }


# --- Trace record building ---


def test_build_trace_record():
    run = _sample_run_dict()
    record = _build_trace_record(run)
    assert record["run_id"] == "run-001"
    assert record["status"] == "completed"
    assert len(record["steps"]) == 2
    assert record["steps"][0]["action_type"] == "click"
    assert record["steps"][1]["target"] == "Material ID"
    assert "collected_at" in record


def test_build_trace_strips_large_fields():
    """Trace record should not contain result_data (screenshots/DOM)."""
    run = _sample_run_dict()
    record = _build_trace_record(run)
    for step in record["steps"]:
        assert "result_data" not in step
        assert "action_sent" not in step


def test_extract_action_type():
    result = {"action_sent": {"action_type": "click"}}
    assert _extract_action_type(result) == "click"


def test_extract_action_type_missing():
    assert _extract_action_type({}) is None
    assert _extract_action_type({"action_sent": None}) is None


def test_calc_duration():
    result = {"started_at": 1000.0, "finished_at": 1002.5}
    assert _calc_duration(result) == 2500


def test_calc_duration_missing():
    assert _calc_duration({}) is None
    assert _calc_duration({"started_at": 1000.0}) is None


# --- Save and retrieve ---


def test_save_and_get_trace():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            run = _sample_run_dict()
            path = save_trace(run)
            assert path is not None
            assert os.path.exists(path)

            # Retrieve it
            found = get_trace("run-001")
            assert found is not None
            assert found["run_id"] == "run-001"
            assert len(found["steps"]) == 2


def test_save_skips_pending_run():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            run = _sample_run_dict(status="pending")
            path = save_trace(run)
            assert path is None


def test_save_aborted_run():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            run = _sample_run_dict(status="aborted")
            path = save_trace(run)
            assert path is not None


def test_get_trace_not_found():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            assert get_trace("nonexistent") is None


# --- Export and stats ---


def test_export_traces():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            save_trace(_sample_run_dict("run-1"))
            save_trace(_sample_run_dict("run-2"))

            records = export_traces(days=7)
            assert len(records) == 2


def test_trace_stats():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            save_trace(_sample_run_dict("run-1"))
            save_trace(_sample_run_dict("run-2", status="aborted"))

            stats = trace_stats()
            assert stats["total_traces"] == 2
            assert stats["total_steps"] == 4
            assert stats["files"] == 1
            assert stats["statuses"]["completed"] == 1
            assert stats["statuses"]["aborted"] == 1


def test_trace_stats_empty():
    with tempfile.TemporaryDirectory() as tmpdir:
        with patch("backend.traces.TRACES_DIR", __import__("pathlib").Path(tmpdir)):
            stats = trace_stats()
            assert stats["total_traces"] == 0


# --- API endpoints ---


def test_traces_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/traces")
    assert r.status_code == 200
    data = r.json()
    assert "traces" in data
    assert "stats" in data


def test_trace_not_found_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/traces/nonexistent-run-id")
    assert r.status_code == 200
    assert "error" in r.json()
