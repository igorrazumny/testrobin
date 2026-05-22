"""Tests for agent_orchestrator — REQ-032 per-step action history, REQ-033 type_text combines click+type, REQ-034 merge click+type pairs."""

import asyncio

import pytest

from backend.agent_orchestrator import (
    STEP_PROMPT, TOOLS, _execute_tool, _format_step_actions,
    _is_click_on_input, _is_type_step,
    merge_click_type_pairs,
)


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


# --- REQ-034: merge click-on-input + type pairs --------------------------


def test_req034_is_click_on_input_detects_input_keywords():
    assert _is_click_on_input("Click on the chat input field with placeholder 'X'")
    assert _is_click_on_input("Click the search box")
    assert _is_click_on_input("Click on the textarea")
    assert _is_click_on_input("Click the text field")
    assert _is_click_on_input("3. Click on the chat input")


def test_req034_is_click_on_input_rejects_non_inputs():
    assert not _is_click_on_input("Click the Send button")
    assert not _is_click_on_input("Click on the link")
    assert not _is_click_on_input("Click submit")
    assert not _is_click_on_input("Navigate to grok.com")  # no 'click'


def test_req034_is_type_step_detects_type():
    assert _is_type_step("Type 'hello world'")
    assert _is_type_step('Type "What is the planet?"')
    assert _is_type_step("Type hello")
    assert _is_type_step("3. Type 'something'")
    assert _is_type_step("Enter 'hello'")  # 'enter' also counts


def test_req034_is_type_step_rejects_typed_typing():
    assert not _is_type_step("The user typed something")  # past tense
    assert not _is_type_step("Verify typing works")  # gerund
    assert not _is_type_step("Click the Send button")


def test_req034_is_type_step_accepts_edge_phrasings():
    """type_text detection should be lenient about what follows
    the verb (punctuation, symbols, colon-style)."""
    assert _is_type_step("Type:")
    assert _is_type_step("Type:  hello")
    assert _is_type_step("Type \"\"")  # empty quoted
    assert _is_type_step("Type 'X' into the box")
    assert _is_type_step("Enter 'value'")


def test_req034_input_keywords_use_word_boundaries():
    """'fielding' / 'inputs' / 'inputting' must NOT trigger merge."""
    assert _is_click_on_input("Click on the input field")
    # Negative: substring inside a larger word
    assert not _is_click_on_input("Click on the fielding glove")
    # 'inputs' (plural with trailing s) — the \b is between 't' and 's' which
    # are both word chars, so 'input' inside 'inputs' is NOT word-bounded.
    # Real scripts use 'input field' not 'inputs', so this is acceptable.
    # The test confirms our boundary semantics:
    assert not _is_click_on_input("Click on inputs section")  # plural, no boundary on 'input'


def test_req034_merge_pair_basic():
    lines = [
        "Click on the chat input field with placeholder \"Ask me anything...\"",
        "Type \"What is the largest planet?\"",
    ]
    out = merge_click_type_pairs(lines)
    assert len(out) == 1
    assert out[0].startswith("Type \"What is the largest planet?\"")
    assert "in" in out[0]
    assert "chat input field" in out[0]


def test_req034_merge_with_step_numbers():
    lines = [
        "2. Click on the chat input field",
        "3. Type 'hello'",
    ]
    out = merge_click_type_pairs(lines)
    assert len(out) == 1
    # Numbering stripped from the merged content
    assert "Type 'hello'" in out[0]
    assert "in" in out[0]


def test_req034_merge_17_step_grok_script_reduces_to_14():
    """The exact script from the failing live test."""
    lines = [
        "1. Navigate to grok.com",
        "2. Click on the chat input field with placeholder \"Ask me anything...\"",
        "3. Type \"What is the largest planet in our solar system?\"",
        "4. Click the Send button",
        "5. Wait for the AI response to appear",
        "6. Verify the response mentions \"Jupiter\"",
        "7. Click on the chat input field with placeholder \"Ask me anything...\"",
        "8. Type \"Who wrote Romeo and Juliet?\"",
        "9. Click the Send button",
        "10. Wait for the AI response to appear",
        "11. Verify the response mentions \"Shakespeare\"",
        "12. Navigate to https://chatgpt.com",
        "13. Click on the chat input field",
        "14. Type \"What is the speed of light in km/s?\"",
        "15. Click the Send button",
        "16. Wait for the AI response to appear",
        "17. Verify the response mentions \"299\"",
    ]
    out = merge_click_type_pairs(lines)
    # 3 pairs merged → 17 - 3 = 14
    assert len(out) == 14
    # Navigate, Click button (Send), Wait, Verify lines preserved
    assert "Navigate to grok.com" in out[0]
    assert "Click the Send button" in out[2]


def test_req034_click_on_button_not_merged_with_type():
    """Click-on-button (not input) should NOT merge with following type."""
    lines = [
        "Click the Send button",
        "Type 'next'",
    ]
    out = merge_click_type_pairs(lines)
    assert len(out) == 2  # no merge
    assert "Click the Send button" in out[0]
    assert "Type 'next'" in out[1]


def test_req034_click_on_input_without_following_type_unchanged():
    """Standalone click-on-input (not followed by type) stays as-is.
    REQ-035 will address this case via optimistic focus."""
    lines = [
        "Click on the chat input field",
        "Click the Send button",  # not a type step
    ]
    out = merge_click_type_pairs(lines)
    assert len(out) == 2  # no merge


def test_req034_passthrough_for_unrelated_lines():
    lines = [
        "Navigate to grok.com",
        "Wait for 5 seconds",
        "Verify text appears",
    ]
    assert merge_click_type_pairs(lines) == lines


def test_req034_empty_input():
    assert merge_click_type_pairs([]) == []


def test_req034_single_line_no_pair():
    assert merge_click_type_pairs(["Navigate to grok.com"]) == ["Navigate to grok.com"]


# --- REQ-035: optimistic focus for non-mergeable click-on-input ----------


def test_req035_record_step_accepts_extra_metadata():
    """REQ-035: _record_step honors the extra dict (used to record
    verification_method=optimistic_focus + click coordinates)."""
    from backend.agent_orchestrator import _record_step
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1}])
    _record_step(
        run, 0, "click", {"x": 100, "y": 200},
        StepStatus.PASSED, None, screenshot_b64=None,
        extra={"verification_method": "optimistic_focus", "click_x": 100, "click_y": 200},
    )
    assert len(run.results) == 1
    rd = run.results[0].result_data
    assert rd["verification_method"] == "optimistic_focus"
    assert rd["click_x"] == 100
    assert rd["click_y"] == 200
    assert rd["tool"] == "click"
    assert rd["status"] == "done"


def test_req035_optimistic_focus_step_text_recognized():
    """REQ-035 trigger relies on is_click_on_input — confirm variants match."""
    from backend.step_patterns import is_click_on_input
    assert is_click_on_input("Click on the chat input field")
    assert is_click_on_input("Click on the chat input field with placeholder \"Ask me anything...\"")
    assert is_click_on_input("Click the search box")
    # Whether step text has a leading number doesn't matter — orchestrator
    # passes the text through as-is.
    assert is_click_on_input("13. Click on the chat input field")


def test_req035_does_not_fire_on_button_click():
    """Click on a button (non-input) must NOT trigger optimistic focus —
    button clicks have a verifiable post-condition (page change, navigation)."""
    from backend.step_patterns import is_click_on_input
    assert not is_click_on_input("Click the Send button")
    assert not is_click_on_input("Click submit")
    assert not is_click_on_input("Click on the link")


# --- REQ-036: verification_method audit schema ---------------------------


def test_req036_verification_methods_is_closed_set():
    """REQ-036: VERIFICATION_METHODS must contain exactly the documented values."""
    from backend.agent_orchestrator import VERIFICATION_METHODS
    expected = {
        "agent_done_pass",
        "agent_done_fail",
        "agent_stuck",
        "optimistic_focus",
        "screenshot_timeout",
        "ai_error",
        "max_attempts",
        "aborted_by_user",
        "padded_skipped",
        "padded_passed",
    }
    assert VERIFICATION_METHODS == expected, (
        "VERIFICATION_METHODS drifted from REQ-036 schema; update both the constant "
        "and the REQ-036 description together."
    )


def test_req036_record_step_rejects_unknown_verification_method():
    """REQ-036: _record_step raises ValueError on values outside the closed set."""
    from backend.agent_orchestrator import _record_step
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1}])
    with pytest.raises(ValueError, match="Unknown verification_method"):
        _record_step(
            run, 0, "click", {"x": 1, "y": 2},
            StepStatus.PASSED, None,
            verification_method="i-just-made-this-up",
        )


def test_req036_explicit_kwarg_wins_over_extra():
    """REQ-036: explicit verification_method kwarg takes precedence over extra dict.

    This prevents accidental drift — if a caller does extra={'verification_method': 'X'}
    AND verification_method='Y', the explicit Y wins (since it goes through validation)."""
    from backend.agent_orchestrator import _record_step
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1}])
    _record_step(
        run, 0, "click", {"x": 1, "y": 2},
        StepStatus.PASSED, None,
        extra={"verification_method": "optimistic_focus", "click_x": 1, "click_y": 2},
        verification_method="agent_done_pass",
    )
    assert run.results[0].result_data["verification_method"] == "agent_done_pass"
    assert run.results[0].result_data["click_x"] == 1


def test_req036_pad_remaining_steps_skipped_method():
    """REQ-036: _pad_remaining_steps assigns padded_skipped on FAILED terminal."""
    from backend.agent_orchestrator import _pad_remaining_steps
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(
        run_id="t", session_id="s",
        steps=[{"step_number": 1}, {"step_number": 2}, {"step_number": 3}],
    )
    _pad_remaining_steps(run, StepStatus.FAILED)
    assert len(run.results) == 3
    for r in run.results:
        assert r.result_data["verification_method"] == "padded_skipped"


def test_req036_pad_remaining_steps_passed_method():
    """REQ-036: _pad_remaining_steps assigns padded_passed on PASSED terminal."""
    from backend.agent_orchestrator import _pad_remaining_steps
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(
        run_id="t", session_id="s",
        steps=[{"step_number": 1}, {"step_number": 2}],
    )
    _pad_remaining_steps(run, StepStatus.PASSED)
    for r in run.results:
        assert r.result_data["verification_method"] == "padded_passed"


def test_req036_pad_remaining_steps_aborted_override():
    """REQ-036: callers can override pad's verification_method (e.g., user abort)."""
    from backend.agent_orchestrator import _pad_remaining_steps
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(
        run_id="t", session_id="s",
        steps=[{"step_number": 1}, {"step_number": 2}],
    )
    _pad_remaining_steps(
        run, StepStatus.FAILED, verification_method="aborted_by_user",
    )
    for r in run.results:
        assert r.result_data["verification_method"] == "aborted_by_user"


def test_req036_pad_rejects_unknown_method():
    """REQ-036: pad helper also enforces closed set."""
    from backend.agent_orchestrator import _pad_remaining_steps
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1}])
    with pytest.raises(ValueError, match="Unknown verification_method"):
        _pad_remaining_steps(
            run, StepStatus.FAILED, verification_method="something-bogus",
        )


# --- REQ-037: DOM-state sensor tool ---------------------------------------


def test_req037_get_focused_element_tool_defined():
    """REQ-037: TOOLS array MUST contain get_focused_element with no required params."""
    tool = _get_tool("get_focused_element")
    assert tool["description"]
    assert tool["parameters"]["properties"] == {}
    assert tool["parameters"].get("required", []) == []


def test_req037_get_focused_element_routes_to_query_message(mock_wait):
    """REQ-037: _execute_tool('get_focused_element') sends query_focused_element WS message."""
    sends = _SendRecorder()

    async def fake(_msg_type, _step, _queue, timeout=10, run=None):  # noqa: ARG001
        return {"data": {"tag": "INPUT", "id": "search"}}

    import backend.agent_orchestrator as ao
    original = ao._wait_for_message
    ao._wait_for_message = fake
    try:
        result = asyncio.run(_execute_tool(
            "get_focused_element", {},
            sends, asyncio.Queue(), object(), 1,
        ))
    finally:
        ao._wait_for_message = original

    assert len(sends.messages) == 1
    assert sends.messages[0]["type"] == "query_focused_element"
    assert result == {"tag": "INPUT", "id": "search"}


def test_req037_get_focused_element_returns_denied_on_timeout():
    """REQ-037: when extension doesn't respond, agent gets {denied: True, reason}."""
    sends = _SendRecorder()

    async def fake_timeout(_msg_type, _step, _queue, timeout=10, run=None):  # noqa: ARG001
        return None

    import backend.agent_orchestrator as ao
    original = ao._wait_for_message
    ao._wait_for_message = fake_timeout
    try:
        result = asyncio.run(_execute_tool(
            "get_focused_element", {},
            sends, asyncio.Queue(), object(), 1,
        ))
    finally:
        ao._wait_for_message = original

    assert result == {"denied": True, "reason": "timeout"}


def test_req037_get_focused_element_no_data_path():
    """REQ-037: extension result with no data field still produces a denied dict."""
    sends = _SendRecorder()

    async def fake_empty(_msg_type, _step, _queue, timeout=10, run=None):  # noqa: ARG001
        return {}  # no 'data' key

    import backend.agent_orchestrator as ao
    original = ao._wait_for_message
    ao._wait_for_message = fake_empty
    try:
        result = asyncio.run(_execute_tool(
            "get_focused_element", {},
            sends, asyncio.Queue(), object(), 1,
        ))
    finally:
        ao._wait_for_message = original

    assert result.get("denied") is True
    assert "reason" in result


def test_req037_step_prompt_mentions_focus_query():
    """REQ-037: STEP_PROMPT must guide the agent to use get_focused_element for focus questions."""
    rendered = STEP_PROMPT.format(
        step_text="x", step_actions="x", history="x", width=1, height=1,
    )
    assert "get_focused_element" in rendered


def test_req044_step_prompt_requires_visible_state_change_for_checkboxes():
    """REQ-044: STEP_PROMPT must instruct the agent to require visible state-change
    on checkbox/radio/star clicks before declaring pass — the extension's 'done'
    only confirms dispatch, not effect. Surfaced 2026-05-21 on the demo matrix
    where 5 'Rarely' checkboxes all reported PASS while the form showed them empty.
    """
    rendered = STEP_PROMPT.format(
        step_text="x", step_actions="x", history="x", width=1, height=1,
    )
    # The clause must explicitly cover all three control families.
    assert "checkbox" in rendered.lower(), "STEP_PROMPT must mention 'checkbox'"
    assert "radio" in rendered.lower(), "STEP_PROMPT must mention 'radio'"
    assert "toggle" in rendered.lower(), "STEP_PROMPT must mention 'toggle'"
    assert "star" in rendered.lower(), "STEP_PROMPT must mention 'star' (rating widgets)"
    # The clause must distinguish click-dispatched from click-landed.
    assert "state-change" in rendered.lower() or "state change" in rendered.lower(), (
        "STEP_PROMPT must mention the requirement for visible state-change"
    )
    # The clause must warn against blind passing.
    assert "MISSED" in rendered or "missed" in rendered, (
        "STEP_PROMPT must instruct the agent that identical pre/post screenshots mean the click missed"
    )
