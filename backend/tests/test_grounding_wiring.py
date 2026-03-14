"""Tests for TR-802: grounding wired into orchestrator."""

import asyncio
from unittest.mock import patch

import pytest

from backend.orchestrator import (
    ExecutionRun,
    RunStatus,
    StepStatus,
    execute_run,
)


def _make_step(num, action="click", target="Login button", value=None):
    return {
        "step_number": num,
        "intent": f"Step {num}",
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
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_lookup_called_with_app_url(mock_lookup):
    """lookup_selector is called when app_url is set."""
    mock_lookup.return_value = None  # cache miss
    steps = [_make_step(1)]
    run = ExecutionRun("r-g1", "s1", steps, app_url="https://pkm.emerson.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    mock_lookup.assert_called_once_with("https://pkm.emerson.com", "Login button")


@pytest.mark.asyncio
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_not_called_without_app_url(mock_lookup):
    """lookup_selector is NOT called when app_url is empty."""
    steps = [_make_step(1)]
    run = ExecutionRun("r-g2", "s1", steps)  # no app_url
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    mock_lookup.assert_not_called()


@pytest.mark.asyncio
@patch("backend.orchestrator.learn_selector")
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_cached_selector_used(mock_lookup, mock_learn):
    """Cached selector replaces original target in command."""
    mock_lookup.return_value = {
        "selector": "#login-btn",
        "strategy": "dom",
        "confidence": 0.9,
    }
    steps = [_make_step(1, target="Login button")]
    run = ExecutionRun("r-g3", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    # Command should use cached selector, not original target
    actions = [m for m in sender.sent if m.get("type") == "execute_action"]
    sent_target = actions[0]["action"]["target"]
    assert sent_target == "#login-btn"


@pytest.mark.asyncio
@patch("backend.orchestrator.learn_selector")
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_learn_on_success(mock_lookup, mock_learn):
    """learn_selector is called after a successful step."""
    mock_lookup.return_value = None
    steps = [_make_step(1, target="Save button")]
    run = ExecutionRun("r-g4", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    mock_learn.assert_called_once_with(
        app_url="https://app.example.com",
        target="Save button",
        selector="Save button",  # no grounded selector, uses original
        strategy="dom",
    )


@pytest.mark.asyncio
@patch("backend.orchestrator.learn_selector")
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_learn_cached_strategy(mock_lookup, mock_learn):
    """learn_selector records 'cached' strategy when grounded selector was used."""
    mock_lookup.return_value = {
        "selector": "#save-btn",
        "strategy": "dom",
        "confidence": 0.8,
    }
    steps = [_make_step(1, target="Save button")]
    run = ExecutionRun("r-g5", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "done"}},
    ])

    await execute_run(run, sender, queue)

    mock_learn.assert_called_once_with(
        app_url="https://app.example.com",
        target="Save button",
        selector="#save-btn",
        strategy="cached",
    )


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm", return_value={"suggestions": []})
@patch("backend.orchestrator.record_failure")
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_failure_recorded_on_permanent_error(mock_lookup, mock_fail, _):
    """record_failure is called on permanent errors (element_not_found)."""
    mock_lookup.return_value = None
    steps = [_make_step(1, target="Missing button")]
    run = ExecutionRun("r-g6", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "element_not_found"}},
    ])

    await execute_run(run, sender, queue)

    mock_fail.assert_called_once_with("https://app.example.com", "Missing button")


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm", return_value={"suggestions": []})
@patch("backend.orchestrator.record_failure")
@patch("backend.orchestrator.lookup_selector")
async def test_grounding_failure_recorded_after_retries_exhausted(mock_lookup, mock_fail, _):
    """record_failure called after all retries fail on transient errors."""
    mock_lookup.return_value = None
    steps = [_make_step(1, target="Flaky button")]
    run = ExecutionRun("r-g7", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "net"}},
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "net"}},
        {"type": "action_result", "step": 1, "data": {"status": "error", "error": "net"}},
    ])

    await execute_run(run, sender, queue)

    mock_fail.assert_called_once_with("https://app.example.com", "Flaky button")


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm", return_value={"suggestions": []})
@patch("backend.orchestrator.vision_fallback")
@patch("backend.orchestrator.record_failure")
@patch("backend.orchestrator.lookup_selector")
async def test_vision_fallback_called_with_screenshot(mock_lookup, mock_fail, mock_vision, _):
    """vision_fallback is called when screenshot is in the error response."""
    mock_lookup.return_value = None
    mock_vision.return_value = {
        "found": True,
        "suggested_selector": "#btn-login",
    }
    steps = [_make_step(1, target="Login")]
    run = ExecutionRun("r-g8", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([{
        "type": "action_result",
        "step": 1,
        "data": {
            "status": "element_not_found",
            "evidence": {
                "after_screenshot": "data:image/png;base64,c2NyZWVuc2hvdA==",
            },
        },
    }])

    result = await execute_run(run, sender, queue)

    mock_vision.assert_called_once_with("c2NyZWVuc2hvdA==", "Login")
    # Vision suggestion stored in result_data
    assert result.results[0].result_data["vision_suggestion"]["found"] is True


@pytest.mark.asyncio
@patch("backend.orchestrator.ask_brainstorm", return_value={"suggestions": []})
@patch("backend.orchestrator.vision_fallback")
@patch("backend.orchestrator.record_failure")
@patch("backend.orchestrator.lookup_selector")
async def test_vision_fallback_skipped_without_screenshot(mock_lookup, mock_fail, mock_vision, _):
    """vision_fallback is NOT called when no screenshot in response."""
    mock_lookup.return_value = None
    steps = [_make_step(1, target="Login")]
    run = ExecutionRun("r-g9", "s1", steps, app_url="https://app.example.com")
    sender = FakeSender()
    queue = _q([{
        "type": "action_result",
        "step": 1,
        "data": {"status": "element_not_found"},
    }])

    await execute_run(run, sender, queue)

    mock_vision.assert_not_called()
