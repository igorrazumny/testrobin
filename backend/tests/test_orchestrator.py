"""Tests for AI orchestrator — agentic loop."""

import asyncio
from unittest.mock import patch

import pytest

from backend.orchestrator import (
    ACTION_TIMEOUTS,
    ExecutionRun,
    MAX_CONSECUTIVE_FAILURES,
    PERMANENT_ERRORS,
    RunStatus,
    StepResult,
    StepStatus,
    TRANSIENT_ERRORS,
    VALID_ACTIONS,
    VISION_ACTIONS,
    _build_test_context,
    _format_dom_context,
    execute_run,
)


def _make_step(num, action="navigate", target="https://example.com",
               value=None, expected=""):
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


# --- Screenshot + vision helpers for vision-path tests ---

_FAKE_VIEWPORT = {
    "width": 1920, "height": 1080,
    "scrollX": 0, "scrollY": 0,
    "pageWidth": 1920, "pageHeight": 3000,
    "devicePixelRatio": 2,
}


def _ss(step):
    """Screenshot result message for a step."""
    return {
        "type": "screenshot_result", "step": step,
        "data": {"screenshot": "data:image/png;base64,AAAA", "viewport": _FAKE_VIEWPORT},
    }


def _ar(step, status="done", **extra):
    """Action result message for a step."""
    return {"type": "action_result", "step": step, "data": {"status": status, **extra}}


def _vision_found(x=500, y=300, conf=0.95):
    """Mock return for vision_locate — element found."""
    return {"found": True, "x": x, "y": y, "confidence": conf,
            "description": "Found the element"}


def _vision_not_found(hint="below"):
    """Mock return for vision_locate — element not visible."""
    return {"found": False, "hint": hint, "confidence": 0.0,
            "description": "Element not visible"}


# ====================================================================
# Run-level behavior tests (use navigate — direct path, no vision mock)
# ====================================================================

@pytest.mark.asyncio
async def test_single_step_pass():
    steps = [_make_step(1)]
    run = ExecutionRun("r1", "s1", steps)
    sender = FakeSender()
    queue = _q([_ar(1)])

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
    steps = [_make_step(1), _make_step(2), _make_step(3)]
    run = ExecutionRun("r2", "s1", steps)
    sender = FakeSender()
    queue = _q([_ar(1), _ar(2), _ar(3)])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert len(result.results) == 3
    assert all(r.status == StepStatus.PASSED for r in result.results)
    assert result.to_dict()["summary"]["passed"] == 3


@pytest.mark.asyncio
async def test_single_failure_continues():
    """A single step failure does NOT abort — error tolerance continues."""
    steps = [_make_step(1), _make_step(2)]
    run = ExecutionRun("r3", "s1", steps)
    sender = FakeSender()
    queue = _q([
        _ar(1, "error", error="not found"),
        _ar(1, "error", error="not found"),
        _ar(1, "error", error="not found"),
        _ar(2),  # step 2 executes and passes
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.FAILED
    assert result.results[1].status == StepStatus.PASSED
    assert result.to_dict()["summary"]["failed"] == 1
    assert result.to_dict()["summary"]["passed"] == 1


@pytest.mark.asyncio
async def test_consecutive_failures_abort():
    """Two consecutive failures abort remaining steps."""
    steps = [_make_step(1), _make_step(2), _make_step(3)]
    run = ExecutionRun("r3b", "s1", steps)
    sender = FakeSender()
    queue = _q([
        _ar(1, "error", error="not found"),
        _ar(1, "error", error="not found"),
        _ar(1, "error", error="not found"),
        _ar(2, "error", error="also broken"),
        _ar(2, "error", error="also broken"),
        _ar(2, "error", error="also broken"),
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.ABORTED
    assert result.results[0].status == StepStatus.FAILED
    assert result.results[1].status == StepStatus.FAILED
    assert result.results[2].status == StepStatus.SKIPPED
    assert result.to_dict()["summary"]["failed"] == 2
    assert result.to_dict()["summary"]["skipped"] == 1


@pytest.mark.asyncio
async def test_step_retry_then_pass():
    steps = [_make_step(1)]
    run = ExecutionRun("r4", "s1", steps)
    sender = FakeSender()
    queue = _q([
        _ar(1, "error", error="flaky"),
        _ar(1),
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
    queue = _q([_ar(1, "element_not_found")])

    result = await execute_run(run, sender, queue)

    assert result.results[0].status == StepStatus.FAILED
    assert "element_not_found" in result.results[0].error
    assert result.results[0].retries == 0


@pytest.mark.asyncio
async def test_run_summary():
    """Step 2 fails, step 3 still executes (error tolerance)."""
    steps = [_make_step(1), _make_step(2), _make_step(3)]
    run = ExecutionRun("r6", "s1", steps)
    sender = FakeSender()
    queue = _q([
        _ar(1),
        _ar(2, "error", error="x"),
        _ar(2, "error", error="x"),
        _ar(2, "error", error="x"),
        _ar(3),  # step 3 executes despite step 2 failure
    ])

    result = await execute_run(run, sender, queue)
    summary = result.to_dict()["summary"]

    assert summary["passed"] == 2
    assert summary["failed"] == 1
    assert summary["skipped"] == 0
    assert summary["total"] == 3
    assert result.status == RunStatus.COMPLETED


@pytest.mark.asyncio
async def test_transient_error_retries():
    """Transient errors (network) should be retried with backoff."""
    steps = [_make_step(1)]
    run = ExecutionRun("r-trans", "s1", steps)
    sender = FakeSender()
    queue = _q([
        _ar(1, "error", error="network issue"),
        _ar(1),
    ])

    result = await execute_run(run, sender, queue)
    assert result.results[0].status == StepStatus.PASSED
    assert result.results[0].retries == 1


@pytest.mark.asyncio
async def test_single_element_not_found_continues():
    """element_not_found is one failure — error tolerance continues."""
    steps = [_make_step(1), _make_step(2)]
    run = ExecutionRun("r-graceful", "s1", steps)
    sender = FakeSender()
    queue = _q([_ar(1, "element_not_found"), _ar(2)])

    result = await execute_run(run, sender, queue)
    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.FAILED
    assert result.results[1].status == StepStatus.PASSED
    assert len(result.results) == 2


@pytest.mark.asyncio
async def test_failure_then_pass_resets_counter():
    """A pass after a failure resets the consecutive counter."""
    steps = [_make_step(1), _make_step(2), _make_step(3), _make_step(4)]
    run = ExecutionRun("r-reset", "s1", steps)
    sender = FakeSender()
    queue = _q([
        _ar(1, "element_not_found"),  # step 1 fails (consecutive=1)
        _ar(2),                        # step 2 passes (consecutive=0)
        _ar(3, "element_not_found"),  # step 3 fails (consecutive=1)
        _ar(4),                        # step 4 passes (consecutive=0)
    ])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    assert result.results[0].status == StepStatus.FAILED
    assert result.results[1].status == StepStatus.PASSED
    assert result.results[2].status == StepStatus.FAILED
    assert result.results[3].status == StepStatus.PASSED
    assert result.to_dict()["summary"]["passed"] == 2
    assert result.to_dict()["summary"]["failed"] == 2


def test_consecutive_failures_config():
    """Verify consecutive failures threshold is configured."""
    assert MAX_CONSECUTIVE_FAILURES >= 2


# ====================================================================
# Vision path tests (click/type/select/clear use screenshot + AI locate)
# ====================================================================

@pytest.mark.asyncio
async def test_vision_step_pass():
    """Vision path: screenshot → locate → click_at → done."""
    with patch("backend.orchestrator.vision_locate",
               return_value=_vision_found(x=500, y=300)) as mock_locate, \
         patch("backend.orchestrator.BACKOFF_BASE", 0.0):
        steps = [_make_step(1, action="click", target="Login button")]
        run = ExecutionRun("rv1", "s1", steps)
        sender = FakeSender()
        queue = _q([_ss(1), _ar(1)])

        result = await execute_run(run, sender, queue)

        assert result.status == RunStatus.COMPLETED
        assert result.results[0].status == StepStatus.PASSED
        mock_locate.assert_called_once()
        types = [m["type"] for m in sender.sent]
        assert "take_screenshot" in types
        assert "click_at" in types


@pytest.mark.asyncio
async def test_vision_type_sends_value():
    """Vision path: type_at includes the value to type."""
    with patch("backend.orchestrator.vision_locate",
               return_value=_vision_found(x=400, y=200)), \
         patch("backend.orchestrator.BACKOFF_BASE", 0.0):
        steps = [_make_step(1, action="type", target="username field", value="admin")]
        run = ExecutionRun("rv2", "s1", steps)
        sender = FakeSender()
        queue = _q([_ss(1), _ar(1)])

        result = await execute_run(run, sender, queue)

        assert result.status == RunStatus.COMPLETED
        type_msg = next(m for m in sender.sent if m["type"] == "type_at")
        assert type_msg["value"] == "admin"
        # DPR=2 → CSS coords = screenshot coords / 2
        assert type_msg["x"] == 200.0  # 400 / 2
        assert type_msg["y"] == 100.0  # 200 / 2


@pytest.mark.asyncio
async def test_vision_scroll_and_find():
    """When vision says 'down', scroll down and find element."""
    with patch("backend.orchestrator.vision_locate",
               side_effect=[
                   _vision_not_found(hint="down"),
                   _vision_found(x=600, y=400),
               ]) as mock_locate, \
         patch("backend.orchestrator.BACKOFF_BASE", 0.0):
        steps = [_make_step(1, action="click", target="Footer link")]
        run = ExecutionRun("rv3", "s1", steps)
        sender = FakeSender()
        queue = _q([
            _ss(1),                                          # initial screenshot
            {"type": "scroll_result", "step": 1,             # scroll response
             "data": {"changed": True, "scrollX": 0, "scrollY": 1080}},
            _ss(1),                                          # post-scroll screenshot
            _ar(1),                                          # click result
        ])

        result = await execute_run(run, sender, queue)

        assert result.status == RunStatus.COMPLETED
        assert result.results[0].status == StepStatus.PASSED
        assert mock_locate.call_count == 2
        types = [m["type"] for m in sender.sent]
        assert "scroll_viewport" in types


@pytest.mark.asyncio
async def test_vision_not_found_fails():
    """When vision can't find element after all retries, step fails (run continues)."""
    with patch("backend.orchestrator.vision_locate",
               return_value=_vision_not_found(hint="down")), \
         patch("backend.orchestrator.BACKOFF_BASE", 0.0):
        steps = [_make_step(1, action="click", target="Search button")]
        run = ExecutionRun("rv4", "s1", steps)
        sender = FakeSender()
        # Need screenshots for each retry + scroll attempts (all hit page boundary)
        msgs = []
        for _ in range(3):  # 3 attempts (1 + MAX_RETRIES)
            msgs.append(_ss(1))  # initial screenshot
            # Scroll attempts — all report no change (boundary hit per direction)
            for _ in range(4):  # down, right, up, left
                msgs.append({"type": "scroll_result", "step": 1,
                             "data": {"changed": False, "scrollX": 0, "scrollY": 0}})
        queue = _q(msgs)

        result = await execute_run(run, sender, queue)

        # Single failure: error tolerance lets run complete (no more steps to skip)
        assert result.status == RunStatus.COMPLETED
        assert result.results[0].status == StepStatus.FAILED
        assert "element_not_found" in result.results[0].error


@pytest.mark.asyncio
async def test_navigate_bypasses_vision():
    """Navigate action uses direct path, not vision."""
    steps = [_make_step(1, action="navigate", target="https://example.com")]
    run = ExecutionRun("rv5", "s1", steps)
    sender = FakeSender()
    queue = _q([_ar(1)])

    result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    types = [m["type"] for m in sender.sent]
    assert "execute_action" in types
    assert "take_screenshot" not in types


# ====================================================================
# Data model + config tests (unchanged)
# ====================================================================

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
    assert VALID_ACTIONS == set(ACTION_TIMEOUTS.keys())
    assert ACTION_TIMEOUTS["click"] < ACTION_TIMEOUTS["navigate"]
    assert ACTION_TIMEOUTS["clear"] < ACTION_TIMEOUTS["verify"]


def test_error_classification():
    """Verify error classification sets."""
    assert not TRANSIENT_ERRORS & PERMANENT_ERRORS
    assert "element_not_found" in PERMANENT_ERRORS
    assert "timeout" in TRANSIENT_ERRORS


def test_vision_actions_config():
    """Vision actions are a subset of valid actions."""
    assert VISION_ACTIONS <= VALID_ACTIONS
    assert "click" in VISION_ACTIONS
    assert "type" in VISION_ACTIONS
    assert "navigate" not in VISION_ACTIONS
    assert "wait" not in VISION_ACTIONS


# ====================================================================
# DOM context tests (REQ-001)
# ====================================================================

_FAKE_DOM = {
    "url": "https://example.com/login",
    "title": "Login — Example App",
    "timestamp": "2026-03-24T00:00:00Z",
    "elementCount": 3,
    "elements": [
        {"tag": "input", "type": "email", "id": "email", "name": "email",
         "role": None, "ariaLabel": "Email address", "label": None,
         "placeholder": "user@example.com", "value": "", "text": "",
         "disabled": False, "rect": {"x": 100, "y": 200, "width": 300, "height": 40}},
        {"tag": "input", "type": "password", "id": "password", "name": "password",
         "role": None, "ariaLabel": None, "label": "Password",
         "placeholder": "Enter password", "value": "", "text": "",
         "disabled": False, "rect": {"x": 100, "y": 260, "width": 300, "height": 40}},
        {"tag": "button", "type": "submit", "id": "login-btn", "name": None,
         "role": None, "ariaLabel": None, "label": None,
         "placeholder": None, "value": "", "text": "Sign In",
         "disabled": True, "rect": {"x": 100, "y": 320, "width": 300, "height": 40}},
    ],
}


def test_format_dom_context_basic():
    """DOM state is formatted into readable text with element details."""
    result = _format_dom_context(_FAKE_DOM)
    assert "3 interactive elements" in result
    assert "Login — Example App" in result
    assert "https://example.com/login" in result
    assert '"Email address"' in result
    assert '"Password"' in result
    assert "DISABLED" in result
    assert 'text="Sign In"' in result


def test_format_dom_context_empty():
    """Empty DOM returns empty string."""
    assert _format_dom_context({}) == ""
    assert _format_dom_context({"elements": []}) == ""


def test_dom_context_in_build_test_context():
    """Cached DOM context is included in _build_test_context output."""
    run = ExecutionRun("r1", "s1", [_make_step(1)])
    run.dom_context = "PAGE DOM (5 interactive elements)\n  - input email"
    ctx = _build_test_context(run, 0)
    assert "PAGE DOM" in ctx
    assert "input email" in ctx


def test_app_context_in_build_test_context():
    """Static app context from uploaded docs is included in AI prompts."""
    run = ExecutionRun("r1", "s1", [_make_step(1)],
                       app_url="https://pkm.example.com",
                       app_context="APPLICATION OVERVIEW\nPKM manages process knowledge.")
    ctx = _build_test_context(run, 0)
    assert "APPLICATION OVERVIEW" in ctx
    assert "PKM manages process knowledge" in ctx
    assert "pkm.example.com" in ctx


def test_app_context_empty_not_included():
    """Empty app_context doesn't add blank lines to context."""
    run = ExecutionRun("r1", "s1", [_make_step(1)], app_context="")
    ctx = _build_test_context(run, 0)
    assert "APPLICATION OVERVIEW" not in ctx


@pytest.mark.asyncio
async def test_vision_step_captures_dom():
    """Vision step sends read_dom and includes DOM context in vision call."""
    steps = [_make_step(1, action="click", target="Login button")]
    run = ExecutionRun("rd1", "s1", steps)
    sender = FakeSender()
    # Queue: dom_state → screenshot → vision finds → action done
    queue = _q([
        {"type": "dom_state", "step": 0, "data": _FAKE_DOM},
        _ss(1),
        _ar(1),
    ])

    with patch("backend.orchestrator.vision_locate", return_value=_vision_found()):
        result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    # Verify read_dom was requested
    types = [m["type"] for m in sender.sent]
    assert "read_dom" in types
    # DOM context is cached on the run
    assert "3 interactive elements" in run.dom_context


@pytest.mark.asyncio
async def test_navigate_invalidates_dom_cache():
    """After navigate, DOM cache is cleared for fresh capture on next step."""
    steps = [
        _make_step(1, action="navigate", target="https://example.com"),
        _make_step(2, action="click", target="Button"),
    ]
    run = ExecutionRun("rd2", "s1", steps)
    run.dom_context = "old stale DOM"
    run._dom_url = "https://old-page.com"
    sender = FakeSender()
    # Queue: navigate done → dom_state for step 2 → screenshot → action done
    queue = _q([
        _ar(1),
        {"type": "dom_state", "step": 0, "data": _FAKE_DOM},
        _ss(2),
        _ar(2),
    ])

    with patch("backend.orchestrator.vision_locate", return_value=_vision_found()):
        result = await execute_run(run, sender, queue)

    assert result.status == RunStatus.COMPLETED
    # DOM was refreshed (not the old stale value)
    assert "3 interactive elements" in run.dom_context
