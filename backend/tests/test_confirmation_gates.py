"""Tests for TR-804: confirmation gates for destructive actions."""

import asyncio
from unittest.mock import patch

import pytest

from backend.orchestrator import (
    ExecutionRun,
    RunStatus,
    StepStatus,
    _is_destructive,
    execute_run,
)


def _make_step(num, action="click", target="button", value=None,
               intent="", destructive=False):
    step = {
        "step_number": num,
        "intent": intent or f"Step {num}",
        "action_type": action,
        "target": target,
        "value": value,
        "expected_result": "",
    }
    if destructive:
        step["destructive"] = True
    return step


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


def test_is_destructive_detection():
    """Keywords and explicit flag correctly identify destructive steps."""
    assert _is_destructive(_make_step(1, destructive=True)) is True
    assert _is_destructive(_make_step(1, target="Delete button")) is True
    assert _is_destructive(_make_step(1, intent="Submit the form")) is True
    assert _is_destructive(_make_step(1, intent="Approve batch")) is True
    assert _is_destructive(_make_step(1, target="Login button")) is False
    assert _is_destructive(_make_step(1, target="Next")) is False


@pytest.mark.asyncio
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_hitl_confirm_allows_execution(mock_lookup):
    """User confirms destructive step -> step executes, decision recorded."""
    steps = [_make_step(1, target="Delete record")]
    run = ExecutionRun("r-hg1", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "hitl_response", "step": 1, "decision": "confirm"},
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.PASSED
    hitl_msgs = [m for m in sender.sent if m.get("type") == "hitl_confirm"]
    assert len(hitl_msgs) == 1
    assert result.results[0].result_data["hitl_intervention"]["decision"] == "confirm"


@pytest.mark.asyncio
async def test_hitl_skip_skips_step():
    """User skips destructive step -> step skipped with decision recorded."""
    steps = [_make_step(1, target="Submit form")]
    run = ExecutionRun("r-hg2", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "hitl_response", "step": 1, "decision": "skip"},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.SKIPPED
    assert "skip" in result.results[0].error
    assert result.results[0].result_data["hitl_intervention"]["decision"] == "skip"


@pytest.mark.asyncio
async def test_hitl_take_over_skips_step():
    """User takes over -> step skipped with take_over decision."""
    steps = [_make_step(1, target="Approve batch release")]
    run = ExecutionRun("r-hg3", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "hitl_response", "step": 1, "decision": "take_over"},
    ])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.SKIPPED
    assert result.results[0].result_data["hitl_intervention"]["decision"] == "take_over"


@pytest.mark.asyncio
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_non_destructive_no_hitl(mock_lookup):
    """Non-destructive step executes without HITL prompt."""
    steps = [_make_step(1, target="Login button")]
    run = ExecutionRun("r-hg4", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.PASSED
    assert not [m for m in sender.sent if m.get("type") == "hitl_confirm"]


@pytest.mark.asyncio
async def test_explicit_destructive_flag():
    """Step with destructive=True triggers HITL regardless of keywords."""
    steps = [_make_step(1, target="Click button", destructive=True)]
    run = ExecutionRun("r-hg5", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "hitl_response", "step": 1, "decision": "skip"},
    ])

    await execute_run(run, sender, queue)

    assert [m for m in sender.sent if m.get("type") == "hitl_confirm"]


@pytest.mark.asyncio
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_mixed_steps_only_destructive_gated(mock_lookup):
    """Only destructive steps get HITL prompt, others execute directly."""
    steps = [
        _make_step(1, target="Login button"),
        _make_step(2, target="Delete record"),
    ]
    run = ExecutionRun("r-hg6", "s1", steps)
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
        {"type": "hitl_response", "step": 2, "decision": "confirm"},
        {"type": "action_result", "step": 2, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.PASSED
    assert result.results[1].status == StepStatus.PASSED
    hitl_msgs = [m for m in sender.sent if m.get("type") == "hitl_confirm"]
    assert len(hitl_msgs) == 1
    assert hitl_msgs[0]["step"] == 2


@pytest.mark.asyncio
@patch("backend.orchestrator.HITL_TIMEOUT", 0.1)
async def test_hitl_timeout_skips_step():
    """HITL timeout -> step skipped automatically."""
    steps = [_make_step(1, target="Delete record")]
    run = ExecutionRun("r-hg7", "s1", steps)
    sender = FakeSender()
    queue = _q([])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.SKIPPED
    assert "skip" in result.results[0].error.lower()


@pytest.mark.asyncio
async def test_hitl_prompt_contains_step_info():
    """HITL prompt includes target and intent for user context."""
    steps = [_make_step(1, target="Approve button", intent="Approve the batch")]
    run = ExecutionRun("r-hg8", "s1", steps)
    sender = FakeSender()
    queue = _q([{"type": "hitl_response", "step": 1, "decision": "skip"}])

    await execute_run(run, sender, queue)

    hitl_msg = [m for m in sender.sent if m.get("type") == "hitl_confirm"][0]
    assert "Approve button" in hitl_msg["prompt"]
    assert "Approve the batch" in hitl_msg["prompt"]
