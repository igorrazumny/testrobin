"""REQ-570: post-scroll FRAME-STABILITY gate (capture until two consecutive frames are
pixel-identical, then act). Don't rely on time estimates — the scroll is
over when the screenshots stop changing. Supersedes the REQ-566 flat post-scroll sleep.
Split out of test_agent_orchestrator.py (1500-line cap)."""

import asyncio
import importlib


def _mk_cap(b64):
    return {"b64": b64, "image_width": 10, "image_height": 10,
            "viewport_width": 10, "viewport_height": 10, "scroll_x": 0, "scroll_y": 0}


def test_req570_env_parsing_max_frames_and_interval(monkeypatch):
    """REQ-570: the gate bounds are env-configurable, ValueError-guarded with logged defaults
    (replaces the deleted REQ-566 env coverage)."""
    import backend.agent_orchestrator as ao
    try:
        for env_frames, exp_frames in [(None, 8), ("4", 4), ("bad", 8)]:
            monkeypatch.delenv("AGENT_SCROLL_STABLE_MAX_FRAMES", raising=False)
            if env_frames is not None:
                monkeypatch.setenv("AGENT_SCROLL_STABLE_MAX_FRAMES", env_frames)
            importlib.reload(ao)
            assert ao.SCROLL_STABLE_MAX_FRAMES == exp_frames, f"frames env={env_frames!r}"
        monkeypatch.delenv("AGENT_SCROLL_STABLE_MAX_FRAMES", raising=False)
        for env_iv, exp_iv in [(None, 0.2), ("0.5", 0.5), ("nope", 0.2)]:
            monkeypatch.delenv("AGENT_SCROLL_STABLE_INTERVAL_S", raising=False)
            if env_iv is not None:
                monkeypatch.setenv("AGENT_SCROLL_STABLE_INTERVAL_S", env_iv)
            importlib.reload(ao)
            assert ao.SCROLL_STABLE_INTERVAL_S == exp_iv, f"interval env={env_iv!r}"
    finally:
        monkeypatch.delenv("AGENT_SCROLL_STABLE_MAX_FRAMES", raising=False)
        monkeypatch.delenv("AGENT_SCROLL_STABLE_INTERVAL_S", raising=False)
        importlib.reload(ao)  # restore module for the rest of the suite


def test_req570_capture_stable_returns_on_two_identical_frames(monkeypatch):
    """REQ-570: the frame-stability gate captures until two consecutive downscaled frames
    are byte-identical, then returns that frame (no reliance on a time estimate)."""
    import backend.agent_orchestrator as ao
    frames = iter(["A", "B", "B", "C"])  # stable on the 3rd capture (B == B)
    calls = {"n": 0}

    async def fake_cap(*a, **k):
        calls["n"] += 1
        return _mk_cap(next(frames))

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(ao, "_capture_screenshot", fake_cap)
    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ao, "SCROLL_STABLE_MAX_FRAMES", 8)
    cap = asyncio.run(ao._capture_stable_screenshot(None, None, None, 5))
    assert cap["b64"] == "B" and calls["n"] == 3


def test_req570_capture_stable_caps_on_animated_page(monkeypatch):
    """REQ-570: an always-changing page can't hang the gate — it stops at
    SCROLL_STABLE_MAX_FRAMES and returns the last frame."""
    import backend.agent_orchestrator as ao
    seq = iter(range(100))
    calls = {"n": 0}

    async def fake_cap(*a, **k):
        calls["n"] += 1
        return _mk_cap(f"frame-{next(seq)}")

    async def no_sleep(_s):
        return None

    monkeypatch.setattr(ao, "_capture_screenshot", fake_cap)
    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ao, "SCROLL_STABLE_MAX_FRAMES", 4)
    cap = asyncio.run(ao._capture_stable_screenshot(None, None, None, 5))
    assert calls["n"] == 4 and cap["b64"] == "frame-3"  # capped, last frame returned


def test_req570_capture_stable_none_on_capture_failure(monkeypatch):
    """REQ-570: a failed capture short-circuits to None so the caller aborts the step."""
    import backend.agent_orchestrator as ao

    async def fake_cap(*a, **k):
        return None

    monkeypatch.setattr(ao, "_capture_screenshot", fake_cap)
    cap = asyncio.run(ao._capture_stable_screenshot(None, None, None, 5))
    assert cap is None


def test_req570_scroll_uses_stability_gate_not_single_capture(monkeypatch):
    """REQ-570: after a SUCCESSFUL scroll the loop routes through _capture_stable_screenshot
    (the gate); non-scroll tools use a single _capture_screenshot."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun
    used = {"stable": 0, "single": 0}

    async def fake_stable(*a, **k):
        used["stable"] += 1
        return _mk_cap("STABLE")

    async def fake_single(*a, **k):
        used["single"] += 1
        return _mk_cap("SINGLE")

    async def fake_exec(name, *a, **k):
        return "scrolled" if name == "scroll" else "done"

    async def fake_wait(*a, **k):
        return {"status": "done"}

    async def no_sleep(_s):
        return None

    responses = [
        {"choices": [{"message": {"content": "s", "tool_calls": [
            {"id": "c0", "function": {"name": "scroll", "arguments": '{"direction": "down"}'}}]}}]},
        {"choices": [{"message": {"content": "d", "tool_calls": [
            {"id": "c1", "function": {"name": "done", "arguments": '{"result": "pass", "summary": "ok"}'}}]}}]},
    ]
    ri = iter(responses)

    def fake_call(role, messages, **k):
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = next(ri)
        return r

    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ao, "_capture_stable_screenshot", fake_stable)
    monkeypatch.setattr(ao, "_capture_screenshot", fake_single)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)

    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": "Scroll then finish"}])

    async def ws_send(_msg):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    assert used["stable"] == 1, "the scroll must use the frame-stability gate"
    assert used["single"] >= 1, "the initial capture uses single _capture_screenshot"


def test_req570_failed_scroll_bypasses_gate(monkeypatch):
    """REQ-570: a FAILED/timed-out scroll (tool_result != 'scrolled') must NOT use the
    frame-stability gate — it falls back to a single capture, same as any non-scroll tool."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun
    used = {"stable": 0, "single": 0}

    async def fake_stable(*a, **k):
        used["stable"] += 1
        return _mk_cap("STABLE")

    async def fake_single(*a, **k):
        used["single"] += 1
        return _mk_cap("SINGLE")

    async def fake_exec(name, *a, **k):
        return "timeout" if name == "scroll" else "done"  # scroll FAILS

    async def fake_wait(*a, **k):
        return {"status": "done"}

    async def no_sleep(_s):
        return None

    responses = [
        {"choices": [{"message": {"content": "s", "tool_calls": [
            {"id": "c0", "function": {"name": "scroll", "arguments": '{"direction": "down"}'}}]}}]},
        {"choices": [{"message": {"content": "d", "tool_calls": [
            {"id": "c1", "function": {"name": "done", "arguments": '{"result": "pass", "summary": "ok"}'}}]}}]},
    ]
    ri = iter(responses)

    def fake_call(role, messages, **k):
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = next(ri)
        return r

    monkeypatch.setattr(ao.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ao, "_capture_stable_screenshot", fake_stable)
    monkeypatch.setattr(ao, "_capture_screenshot", fake_single)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)

    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": "Scroll then finish"}])

    async def ws_send(_msg):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    assert used["stable"] == 0, "a failed scroll must NOT use the frame-stability gate"
    assert used["single"] >= 1, "a failed scroll falls back to a single capture"

