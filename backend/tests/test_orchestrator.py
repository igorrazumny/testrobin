"""Tests for AI orchestrator — agentic loop."""

import asyncio

import pytest

from backend.orchestrator import (
    ExecutionRun,
    RunStatus,
    StepResult,
    StepStatus,
    execute_run,
)


def _make_step(num, action="click", target="button", value=None, expected=""):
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


@pytest.mark.asyncio
async def test_single_step_pass():
    steps = [_make_step(1)]
    run = ExecutionRun("r1", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert len(result.results) == 1
    assert result.results[0].status == StepStatus.PASSED
    types = [m["type"] for m in sender.sent]
    assert "start_run" in types
    assert "execute_action" in types
    assert "finish_run" in types


@pytest.mark.asyncio
async def test_multi_step_all_pass():
    steps = [_make_step(1), _make_step(2, action="type", value="hello"), _make_step(3)]
    run = ExecutionRun("r2", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
        {"type": "action_result", "step": 2, "data": {"status": "done"}},
        {"type": "action_result", "step": 3, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert len(result.results) == 3
    assert all(r.status == StepStatus.PASSED for r in result.results)
    assert result.to_dict()["summary"]["passed"] == 3


@pytest.mark.asyncio
async def test_step_failure_continues():
    steps = [_make_step(1), _make_step(2)]
    run = ExecutionRun("r3", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "not found"}},
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "not found"}},
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "not found"}},
        {"type": "action_result", "step": 2, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.FAILED
    assert result.results[1].status == StepStatus.PASSED
    assert result.to_dict()["summary"]["failed"] == 1
    assert result.to_dict()["summary"]["passed"] == 1


@pytest.mark.asyncio
async def test_step_retry_then_pass():
    steps = [_make_step(1)]
    run = ExecutionRun("r4", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "flaky"}},
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.PASSED
    assert result.results[0].retries == 1


@pytest.mark.asyncio
async def test_element_not_found_permanent():
    """element_not_found is a permanent error — fails immediately, no retries."""
    steps = [_make_step(1)]
    run = ExecutionRun("r5", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.FAILED
    assert "element_not_found" in result.results[0].error
    assert result.results[0].retries == 0  # no retry for permanent errors


@pytest.mark.asyncio
async def test_run_summary():
    steps = [_make_step(1), _make_step(2), _make_step(3)]
    run = ExecutionRun("r6", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
        {"type": "action_result", "step": 2, "data": {"status": "error", "error": "x"}},
        {"type": "action_result", "step": 2, "data": {"status": "error", "error": "x"}},
        {"type": "action_result", "step": 2, "data": {"status": "error", "error": "x"}},
        {"type": "action_result", "step": 3, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)
    summary = result.to_dict()["summary"]

    assert summary["passed"] == 2
    assert summary["failed"] == 1
    assert summary["total"] == 3


@pytest.mark.asyncio
async def test_command_format():
    steps = [_make_step(1, action="type", target="username field", value="admin")]
    run = ExecutionRun("r7", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    # Find the execute_action message (start_run is sent first)
    cmd = next(m for m in sender.sent if m["type"] == "execute_action")
    assert cmd["step"] == 1
    assert cmd["action"]["action_type"] == "type"
    assert cmd["action"]["target"] == "username field"
    assert cmd["action"]["value"] == "admin"


@pytest.mark.asyncio
async def test_step_result_to_dict():
    sr = StepResult(1)
    sr.status = StepStatus.PASSED
    sr.started_at = 1000.0
    sr.finished_at = 1001.5

    d = sr.to_dict()
    assert d["step_number"] == 1
    assert d["status"] == "passed"
    assert d["started_at"] == 1000.0
    assert d["finished_at"] == 1001.5


@pytest.mark.asyncio
async def test_run_to_dict():
    steps = [_make_step(1)]
    run = ExecutionRun("r8", "s1", steps)
    run.status = RunStatus.COMPLETED

    d = run.to_dict()
    assert d["run_id"] == "r8"
    assert d["session_id"] == "s1"
    assert d["status"] == "completed"
    assert d["total_steps"] == 1


def test_execute_endpoint():
    """Test /runs/start endpoint returns error when no extension connected."""
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/runs/start", json={
        "session_id": "nonexistent",
        "steps": [_make_step(1)],
    })
    assert r.status_code == 200
    assert "error" in r.json()
    assert "No session connected" in r.json()["error"]


def test_get_run_not_found():
    """Test /runs/{run_id} returns error for unknown run."""
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.get("/runs/no-such-run")
    assert r.status_code == 200
    assert "error" in r.json()


def test_action_timeouts_config():
    """Verify per-action timeout configuration."""
    from backend.orchestrator import ACTION_TIMEOUTS, VALID_ACTIONS
    # Every valid action has a timeout
    assert VALID_ACTIONS == set(ACTION_TIMEOUTS.keys())
    # Fast actions have shorter timeouts
    assert ACTION_TIMEOUTS["click"] < ACTION_TIMEOUTS["navigate"]
    assert ACTION_TIMEOUTS["clear"] < ACTION_TIMEOUTS["verify"]


def test_error_classification():
    """Verify error classification sets."""
    from backend.orchestrator import TRANSIENT_ERRORS, PERMANENT_ERRORS
    # No overlap between transient and permanent
    assert not TRANSIENT_ERRORS & PERMANENT_ERRORS
    assert "element_not_found" in PERMANENT_ERRORS
    assert "timeout" in TRANSIENT_ERRORS


@pytest.mark.asyncio
async def test_transient_error_retries():
    """Transient errors (network) should be retried with backoff."""
    steps = [_make_step(1)]
    run = ExecutionRun("r-trans", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "network issue"}},
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)
    assert result.results[0].status == StepStatus.PASSED
    assert result.results[0].retries == 1


@pytest.mark.asyncio
async def test_graceful_degradation():
    """Errors don't abort remaining steps — all steps execute."""
    steps = [_make_step(1), _make_step(2)]
    run = ExecutionRun("r-graceful", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
        {"type": "action_result", "step": 2, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)
    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.FAILED
    assert result.results[1].status == StepStatus.PASSED
    assert len(result.results) == 2  # both steps executed
