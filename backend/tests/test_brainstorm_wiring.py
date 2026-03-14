"""Tests for TR-803: brainstorm re-planning wired into orchestrator."""

import asyncio
from unittest.mock import patch

import pytest

from backend.orchestrator import (
    ExecutionRun,
    RunStatus,
    StepStatus,
    execute_run,
)


def _make_step(num, action="click", target="Next button", value=None):
    return {
        "step_number": num,
        "intent": f"Click {target}",
        "action_type": action,
        "target": target,
        "value": value,
        "expected_result": "",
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
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_called_on_failure(mock_lookup, mock_bs):
    """ask_brainstorm is called when a step fails and app_url is set."""
    mock_bs.return_value = {"suggestions": []}  # no suggestions
    steps = [_make_step(1, target="Missing btn")]
    run = ExecutionRun("r-bs1", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
    ])

    await execute_run(run, sender, queue)

    mock_bs.assert_called_once()
    call_kwargs = mock_bs.call_args
    assert call_kwargs[1]["target"] == "Missing btn"
    assert call_kwargs[1]["app_context"] == "https://app.example.com"


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_not_called_without_app_url(mock_lookup, mock_bs):
    """Brainstorm is NOT called when app_url is empty."""
    steps = [_make_step(1)]
    run = ExecutionRun("r-bs2", "s1", steps)  # no app_url
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
    ])

    await execute_run(run, sender, queue)

    mock_bs.assert_not_called()


@pytest.mark.asyncio
@patch("backend.orchestrator.learn_selector")
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_suggestion_retried_and_succeeds(mock_lookup, mock_bs, mock_learn):
    """When brainstorm suggests an alternative that works, step passes."""
    mock_bs.return_value = {
        "suggestions": [{
            "approach": "Try parent container",
            "action_type": "click",
            "target": "#submit-form button",
            "confidence": 0.7,
            "reasoning": "More specific selector",
        }],
        "analysis": "Original target too vague",
    }
    steps = [_make_step(1, target="Next")]
    run = ExecutionRun("r-bs3", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        # First attempt fails
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
        # Brainstorm retry succeeds
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.PASSED
    # Verify the retry used the brainstorm's suggested target
    actions = [m for m in sender.sent if m.get("type") == "execute_action"]
    assert actions[-1]["action"]["target"] == "#submit-form button"


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_suggestion_fails_keeps_original(mock_lookup, mock_bs):
    """When brainstorm suggestion also fails, original failure is kept."""
    mock_bs.return_value = {
        "suggestions": [{
            "approach": "Wait first",
            "action_type": "wait",
            "target": "page load",
            "confidence": 0.4,
            "reasoning": "Maybe not loaded",
        }],
    }
    steps = [_make_step(1, target="Gone button")]
    run = ExecutionRun("r-bs4", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        # Original fails
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
        # Brainstorm retry also fails
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
    ])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.FAILED
    # Original error preserved
    assert "element_not_found" in result.results[0].error


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_picks_highest_confidence(mock_lookup, mock_bs):
    """Brainstorm retry uses the suggestion with highest confidence."""
    mock_bs.return_value = {
        "suggestions": [
            {
                "approach": "Low confidence",
                "action_type": "scroll",
                "target": "page",
                "confidence": 0.2,
            },
            {
                "approach": "High confidence",
                "action_type": "click",
                "target": "#best-selector",
                "confidence": 0.9,
            },
            {
                "approach": "Medium confidence",
                "action_type": "wait",
                "target": "loading",
                "confidence": 0.5,
            },
        ],
    }
    steps = [_make_step(1)]
    run = ExecutionRun("r-bs5", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    # Should have used the highest confidence target
    actions = [m for m in sender.sent if m.get("type") == "execute_action"]
    retry_cmd = actions[-1]
    assert retry_cmd["action"]["target"] == "#best-selector"
    assert retry_cmd["action"]["action_type"] == "click"


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_not_called_on_passed_steps(mock_lookup, mock_bs):
    """Brainstorm is NOT triggered for passing steps."""
    steps = [_make_step(1)]
    run = ExecutionRun("r-bs6", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    mock_bs.assert_not_called()


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm")
@patch("backend.orchestrator.lookup_selector", return_value=None)
async def test_brainstorm_error_history_passed(mock_lookup, mock_bs):
    """Error message from failed step is passed to brainstorm."""
    mock_bs.return_value = {"suggestions": []}
    steps = [_make_step(1)]
    run = ExecutionRun("r-bs7", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1,
         "data": {"status": "element_not_found", "error": "No match for selector"}},
    ])

    await execute_run(run, sender, queue)

    call_kwargs = mock_bs.call_args[1]
    assert "No match for selector" in call_kwargs["error_history"][0]
