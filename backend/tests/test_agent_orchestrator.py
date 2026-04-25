"""Tests for agent_orchestrator — REQ-032 per-step action history, REQ-033 type_text combines click+type."""

import asyncio

import pytest

from backend.agent_orchestrator import STEP_PROMPT, TOOLS, _execute_tool, _format_step_actions


def test_format_step_actions_empty():
    assert "Nothing yet" in _format_step_actions([])


def test_format_step_actions_single_navigate():
    actions = [("navigate", {"url": "https://grok.com"}, "done")]
    out = _format_step_actions(actions)
    assert out == "- navigate(url='https://grok.com') → done"


def test_format_step_actions_strips_description_field():
    actions = [
        ("click", {"x": 540, "y": 480, "description": "chat input"}, "done"),
    ]
    out = _format_step_actions(actions)
    assert "description" not in out
    assert "x=540" in out
    assert "y=480" in out
    assert "→ done" in out


def test_format_step_actions_multiple_calls():
    actions = [
        ("navigate", {"url": "https://grok.com"}, "done"),
        ("click", {"x": 100, "y": 200, "description": "input"}, "done"),
        ("type_text", {"text": "hello"}, "done"),
    ]
    out = _format_step_actions(actions)
    lines = out.split("\n")
    assert len(lines) == 3
    assert lines[0].startswith("- navigate(")
    assert lines[1].startswith("- click(")
    assert lines[2].startswith("- type_text(")


def test_format_step_actions_includes_failed_results():
    actions = [("click", {"x": 0, "y": 0, "description": "x"}, "timeout")]
    out = _format_step_actions(actions)
    assert "→ timeout" in out


def test_format_step_actions_truncates_long_arg_values():
    """Long URLs / typed text must not bloat the prompt unboundedly."""
    long_text = "x" * 500
    actions = [("type_text", {"text": long_text}, "done")]
    out = _format_step_actions(actions)
    assert len(out) < 400  # well under the 500-char raw input
    assert "(truncated)" in out


def test_format_step_actions_handles_non_dict_args():
    """Defensive: malformed tool_args (e.g., LLM returns a string) must not crash."""
    actions = [("click", "not a dict", "done")]
    out = _format_step_actions(actions)
    assert out == "- click() → done"  # coerced to empty args


def test_step_actions_resets_between_steps_simulated():
    """Simulates the per-step accumulator behavior the orchestrator implements:
    each new step starts with an empty list; format reflects that."""
    # Step 1
    step1_actions = []
    step1_actions.append(("navigate", {"url": "https://grok.com"}, "done"))
    out1 = _format_step_actions(step1_actions)
    assert "navigate" in out1

    # Step 2 starts fresh
    step2_actions = []
    out2 = _format_step_actions(step2_actions)
    assert "Nothing yet" in out2
    assert "navigate" not in out2

    # Adding to step 2 shouldn't reflect step 1's history
    step2_actions.append(("click", {"x": 100, "y": 200, "description": "btn"}, "done"))
    out2b = _format_step_actions(step2_actions)
    assert "click" in out2b
    assert "navigate" not in out2b  # step 1's action does not leak in


def test_step_prompt_template_has_required_placeholders():
    """REQ-032: prompt template must include step_actions slot."""
    rendered = STEP_PROMPT.format(
        step_text="Navigate to grok.com",
        step_actions="- navigate(url='https://grok.com') → done",
        history="Nothing yet — this is the first step.",
        width=1024, height=768,
    )
    assert "WHAT YOU TRIED THIS STEP" in rendered
    assert "navigate(url='https://grok.com') → done" in rendered
    assert "Navigate to grok.com" in rendered
    assert "1024x768" in rendered


def test_step_prompt_explicit_about_action_effects_not_being_dirty():
    """The prompt must distinguish agent's own action effects from dirty environment."""
    rendered = STEP_PROMPT.format(
        step_text="x", step_actions="x", history="x", width=1, height=1,
    )
    # The agent must be told that its own actions' effects are NOT dirty environment
    assert "EXCEPTION" in rendered or "your own actions" in rendered.lower()
    # And it must be told to call done(pass) when the page reflects the requested state
    assert "done" in rendered.lower()


def _get_tool(name):
    for t in TOOLS:
        if t["function"]["name"] == name:
            return t["function"]
    raise AssertionError(f"tool {name!r} not found")


def test_req033_type_text_accepts_optional_xy():
    """REQ-033: type_text tool MUST accept optional x and y for click+type atomic call."""
    tool = _get_tool("type_text")
    props = tool["parameters"]["properties"]
    assert "x" in props, "type_text must accept optional x coord (REQ-033)"
    assert "y" in props, "type_text must accept optional y coord (REQ-033)"
    assert "text" in props
    # x, y must NOT be required (backward compatible — type at current focus)
    assert "x" not in tool["parameters"]["required"]
    assert "y" not in tool["parameters"]["required"]
    assert "text" in tool["parameters"]["required"]


def test_req033_type_text_description_does_not_misdirect():
    """REQ-033: type_text description must NOT instruct the agent to click first
    as a separate step. The whole point is that click+type happens in one call."""
    tool = _get_tool("type_text")
    desc = tool["description"]
    # The misleading old phrasing must be gone
    assert "click the target input first" not in desc.lower()
    # The new phrasing should mention the atomic behavior
    assert "x" in desc.lower() and "y" in desc.lower()


def test_req033_prompt_does_not_recommend_separate_click_before_type():
    """REQ-033: prompt rules must NOT tell the agent to click before typing."""
    rendered = STEP_PROMPT.format(
        step_text="Type 'hello'", step_actions="Nothing yet.",
        history="x", width=1024, height=768,
    )
    assert "click input fields before typing" not in rendered.lower()
    # And it should mention type_text(x, y, text) as the right pattern
    assert "type_text(x, y, text)" in rendered or "type_text(x,y,text)" in rendered


# --- Behavioral tests for _execute_tool ---------------------------------


class _SendRecorder:
    """Captures messages passed to the (async) ws_send callable."""
    def __init__(self):
        self.messages = []

    async def __call__(self, msg):
        self.messages.append(msg)


@pytest.fixture
def mock_wait(monkeypatch):
    """Patch _wait_for_message so _execute_tool returns synchronously."""
    async def fake(_msg_type, _step, _queue, timeout=10, run=None):  # noqa: ARG001
        return {"data": {"status": "done"}}
    monkeypatch.setattr("backend.agent_orchestrator._wait_for_message", fake)


def test_req033_execute_type_text_with_xy_forwards_coords(mock_wait):
    """REQ-033 behavioral: type_text(x=100,y=200,text='hi') sends type_at with x=100,y=200."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "type_text", {"text": "hi", "x": 100, "y": 200},
        sends, asyncio.Queue(), object(), 1,
    ))
    assert len(sends.messages) == 1
    msg = sends.messages[0]
    assert msg["type"] == "type_at"
    assert msg["x"] == 100
    assert msg["y"] == 200
    assert msg["value"] == "hi"


def test_req033_execute_type_text_without_xy_uses_zero_sentinel(mock_wait):
    """REQ-033 behavioral: type_text(text='hi') with no coords sends x=0,y=0
    (sentinel meaning 'type at current focus, no click')."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "type_text", {"text": "hi"},
        sends, asyncio.Queue(), object(), 1,
    ))
    assert sends.messages[0]["x"] == 0
    assert sends.messages[0]["y"] == 0
    assert sends.messages[0]["value"] == "hi"


def test_req033_execute_type_text_with_none_coords_normalized_to_zero(mock_wait):
    """REQ-033 behavioral: if LLM returns x=None or y=None (it sometimes does
    when the field is optional), they are normalized to 0 — no TypeError."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "type_text", {"text": "hi", "x": None, "y": None},
        sends, asyncio.Queue(), object(), 1,
    ))
    assert sends.messages[0]["x"] == 0
    assert sends.messages[0]["y"] == 0


def test_req033_execute_type_text_explicit_zero_coords_skips_click_at_extension_layer(mock_wait):
    """REQ-033 behavioral: explicit (0,0) is the documented sentinel — extension
    interprets that as 'no click, just type'. Backend forwards exactly what was given."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "type_text", {"text": "hi", "x": 0, "y": 0},
        sends, asyncio.Queue(), object(), 1,
    ))
    assert sends.messages[0]["x"] == 0
    assert sends.messages[0]["y"] == 0
