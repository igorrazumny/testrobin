"""Tests for TR-801: evidence collection wired into orchestrator."""

import asyncio

import pytest

from backend.evidence import EvidenceRecord, active_evidence
from backend.orchestrator import (
    ExecutionRun,
    RunStatus,
    StepStatus,
    execute_run,
)


def _make_step(num, action="navigate", target="https://example.com", value=None, expected=""):
    return {
        "step_number": num,
        "intent": f"Step {num}",
        "action_type": action,
        "target": target,
        "value": value,
        "expected_result": expected,
    }


class FakeSender:
    def __init__(self):
        self.sent = []

    async def __call__(self, msg):
        self.sent.append(msg)


def _q(responses):
    q = asyncio.Queue()
    for r in responses:
        q.put_nowait(r)
    return q


# --- on_step_complete callback tests ---


@pytest.mark.asyncio
async def test_callback_called_for_each_step():
    """on_step_complete is called once per step."""
    steps = [_make_step(1), _make_step(2), _make_step(3)]
    run = ExecutionRun("r-cb1", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
        {"type": "action_result", "step": 2, "data": {"status": "done"}},
        {"type": "action_result", "step": 3, "data": {"status": "done"}},
    ])

    callback_calls = []

    def on_step(step, result):
        callback_calls.append((step["step_number"], result.status))

    await execute_run(run, sender, queue, on_step_complete=on_step)

    assert len(callback_calls) == 3
    assert callback_calls[0] == (1, StepStatus.PASSED)
    assert callback_calls[1] == (2, StepStatus.PASSED)
    assert callback_calls[2] == (3, StepStatus.PASSED)


@pytest.mark.asyncio
async def test_callback_called_for_failed_and_skipped_steps():
    """Callback fires for failed and passed steps (error tolerance continues)."""
    steps = [_make_step(1), _make_step(2)]
    run = ExecutionRun("r-cb2", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
        {"type": "action_result", "step": 2, "data": {"status": "done"}},
    ])

    callback_calls = []

    def on_step(step, result):
        callback_calls.append((step["step_number"], result.status))

    await execute_run(run, sender, queue, on_step_complete=on_step)

    assert len(callback_calls) == 2
    assert callback_calls[0] == (1, StepStatus.FAILED)
    assert callback_calls[1] == (2, StepStatus.PASSED)


@pytest.mark.asyncio
async def test_callback_called_for_skipped_steps_on_abort():
    """Skipped steps from consecutive errors also trigger callback."""
    steps = [_make_step(1), _make_step(2), _make_step(3)]
    run = ExecutionRun("r-cb3", "s1", steps)
    sender = FakeSender()
    # Two consecutive ERROR results trigger abort, step 3 gets skipped
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "unknown_status"}},
        {"type": "action_result", "step": 2, "data": {"status": "unknown_status"}},
    ])

    callback_calls = []

    def on_step(step, result):
        callback_calls.append((step["step_number"], result.status))

    await execute_run(run, sender, queue, on_step_complete=on_step)

    assert run.status == RunStatus.ABORTED
    assert len(callback_calls) == 3
    assert callback_calls[2] == (3, StepStatus.SKIPPED)


@pytest.mark.asyncio
async def test_no_callback_is_fine():
    """execute_run works without on_step_complete (backward compat)."""
    steps = [_make_step(1)]
    run = ExecutionRun("r-cb4", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert len(result.results) == 1


# --- Evidence wiring in _run_and_trace tests ---


@pytest.mark.asyncio
async def test_evidence_record_created_on_run():
    """Evidence callback populates record with step data."""
    run_id = "test-evidence-run"
    steps = [_make_step(1)]
    sender = FakeSender()
    mock_queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    record = EvidenceRecord(run_id=run_id, title="Test", source_file="test.csv")
    active_evidence[run_id] = record

    def on_step(step, result):
        raw_status = (result.result_data or {}).get("status", result.status.value)
        result_data = {
            "status": raw_status,
            "error": result.error,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
        }
        if result.result_data:
            result_data["evidence"] = result.result_data.get("evidence", {})
        record.add_step_evidence(step, result_data)

    run = ExecutionRun(run_id=run_id, session_id="s1", steps=steps)
    await execute_run(run, sender, mock_queue, on_step_complete=on_step)
    record.finalize()

    assert run_id in active_evidence
    assert len(record.steps) == 1
    assert record.steps[0].actual_status == "done"
    assert record.overall_status == "passed"

    del active_evidence[run_id]


@pytest.mark.asyncio
async def test_evidence_captures_screenshots():
    """Evidence records screenshots from extension response."""
    run_id = "test-screenshots"
    steps = [_make_step(1)]

    sender = FakeSender()
    mock_queue = _q([{
        "type": "action_result",
        "step": 1,
        "data": {
            "status": "done",
            "evidence": {
                "before_screenshot": "data:image/png;base64,aGVsbG8=",
                "after_screenshot": "data:image/png;base64,d29ybGQ=",
            },
        },
    }])

    record = EvidenceRecord(run_id=run_id, title="Test", source_file="test.csv")
    active_evidence[run_id] = record

    def on_step(step, result):
        raw_status = (result.result_data or {}).get("status", result.status.value)
        result_data = {
            "status": raw_status,
            "error": result.error,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
        }
        if result.result_data:
            result_data["evidence"] = result.result_data.get("evidence", {})
        record.add_step_evidence(step, result_data)

    run = ExecutionRun(run_id=run_id, session_id="s1", steps=steps)
    await execute_run(run, sender, mock_queue,
                      on_step_complete=on_step)
    record.finalize()

    assert record.steps[0].before_screenshot is not None
    assert record.steps[0].after_screenshot is not None
    assert "before" in record.steps[0].screenshot_hashes

    del active_evidence[run_id]


def test_reports_endpoint_returns_evidence():
    """GET /reports/{run_id} returns DOCX when evidence exists."""
    from fastapi.testclient import TestClient
    from backend.main import app

    run_id = "test-report-endpoint"
    record = EvidenceRecord(run_id=run_id, title="Login Test", source_file="login.csv")
    record.add_step_evidence(
        _make_step(1), {"status": "done", "evidence": {}}
    )
    record.finalize()
    active_evidence[run_id] = record

    client = TestClient(app)
    r = client.get(f"/reports/{run_id}")

    assert r.status_code == 200
    assert "application/pdf" in r.headers["content-type"]
    assert len(r.content) > 0

    del active_evidence[run_id]


def test_reports_endpoint_404_without_evidence():
    """GET /reports/{run_id} returns error when no evidence exists."""
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/reports/nonexistent-run")
    assert r.status_code == 404
    assert "error" in r.json()


def test_evidence_json_endpoint():
    """GET /evidence/{run_id} returns evidence summary."""
    from fastapi.testclient import TestClient
    from backend.main import app

    run_id = "test-evidence-json"
    record = EvidenceRecord(run_id=run_id, title="Test", source_file="test.csv")
    record.add_step_evidence(_make_step(1), {"status": "done", "evidence": {}})
    record.finalize()
    active_evidence[run_id] = record

    client = TestClient(app)
    r = client.get(f"/evidence/{run_id}")
    assert r.status_code == 200
    data = r.json()
    assert data["run_id"] == run_id
    assert len(data["steps"]) == 1
    assert data["overall_status"] == "passed"

    del active_evidence[run_id]


def test_screenshot_endpoint_returns_image():
    """GET /evidence/{run_id}/screenshots/{step}/{phase} returns PNG."""
    from fastapi.testclient import TestClient
    from backend.main import app

    run_id = "test-screenshot-ep"
    record = EvidenceRecord(run_id=run_id, title="Test", source_file="test.csv")
    record.add_step_evidence(_make_step(1), {
        "status": "done",
        "evidence": {
            "before_screenshot": "data:image/png;base64,aGVsbG8=",
            "after_screenshot": "data:image/png;base64,d29ybGQ=",
        },
    })
    active_evidence[run_id] = record

    client = TestClient(app)
    r = client.get(f"/evidence/{run_id}/screenshots/1/before")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.content == b"hello"

    r2 = client.get(f"/evidence/{run_id}/screenshots/1/after")
    assert r2.content == b"world"

    del active_evidence[run_id]
