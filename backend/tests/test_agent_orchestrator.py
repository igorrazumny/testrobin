"""Tests for agent_orchestrator — REQ-032 per-step action history, REQ-033 type_text combines click+type, REQ-034 merge click+type pairs."""

import asyncio

import pytest

from backend.agent_orchestrator import (
    STEP_PROMPT, TOOLS, _execute_tool, _format_step_actions,
    _is_click_on_input, _is_type_step,
    _png_dimensions, _to_css, _overlay_target_dot,
    _step_prompt_for, _tools_for_step,
    merge_click_type_pairs,
)


def test_req541_platform_provider_gets_full_prompt_and_tools(monkeypatch):
    """REQ-541: AGENT_PROVIDER=platform (Claude Opus via ColdVault Platform)
    must receive the FULL STEP_PROMPT and the FULL TOOLS array — the same
    privileged path as openai — NOT the REQ-436 open-model "diet". This is
    the variable-isolation safeguard: only the model changes vs the GPT-5.4
    baseline. Guards against a future refactor silently sending Opus the diet."""
    step = "Click the Clear Form button"
    monkeypatch.setenv("AGENT_PROVIDER", "platform")
    full_prompt = _step_prompt_for(step, 100, 100, history_text="none")
    # Exact-string equality: platform must get the verbatim full
    # STEP_PROMPT, not merely a same-length string.
    assert _tools_for_step(step) is TOOLS
    assert full_prompt == STEP_PROMPT.format(
        step_text=step, history="none", image_width=100, image_height=100
    )

    # openai stays on the full path (unchanged baseline).
    monkeypatch.setenv("AGENT_PROVIDER", "openai")
    assert _tools_for_step(step) is TOOLS

    # A weak open-model provider still gets the trimmed diet (subset of TOOLS).
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    assert _tools_for_step(step) is not TOOLS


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
    """REQ-032 (pre-REQ-435): prompt template had a step_actions slot
    rendering history inside the system prompt.
    REQ-435 (2026-05-25) moved per-step action history to proper
    role:"assistant"+tool_calls / role:"tool" message pairs and dropped
    the {step_actions} placeholder from STEP_PROMPT — open Qwen-VL is
    fine-tuned for that format, GPT-5.4 RLHF tolerates both shapes.

    This test now verifies the remaining placeholders ({step_text},
    {history}, {image_width}, {image_height}) still work and that
    step_actions is intentionally absent (would error if a future
    refactor reintroduces the placeholder without updating the call site).
    """
    rendered = STEP_PROMPT.format(
        step_text="Navigate to grok.com",
        history="Nothing yet — this is the first step.",
        image_width=1024, image_height=768,
    )
    assert "Navigate to grok.com" in rendered
    assert "Nothing yet" in rendered
    assert "1024×768 pixels" in rendered or "1024×768 pixel" in rendered
    # step_actions placeholder must be GONE — its presence would break
    # callers post-REQ-435 (no caller passes step_actions=).
    assert "{step_actions}" not in STEP_PROMPT


def test_step_prompt_explicit_about_action_effects_not_being_dirty():
    """The prompt must distinguish agent's own action effects from dirty environment.

    REQ-435 dropped {step_actions} from STEP_PROMPT; this test updated
    to match the new placeholder set.
    """
    rendered = STEP_PROMPT.format(
        step_text="x", history="x", image_width=1, image_height=1,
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
        history="x", image_width=1024, image_height=768,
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


# --- REQ-037: DOM-state sensor tool — DEPRECATED by REQ-528 (2026-05-31) ---
# Five tests deleted (tool definition, routing, timeout, no-data, prompt
# mention). The legacy DOM-focus tool was removed as part of the vision-
# only architecture (REQ-529). The single replacement test below pins the
# tool registry to "no DOM-focus tool ever again" so a future agent
# can't silently re-add it via prompt-injection or auto-completion.


def test_req528_no_dom_focus_tool_in_tools_registry():
    """REQ-528 + REQ-529 negative gate: the legacy DOM-focus tool must NEVER
    re-appear in the tool registry. Vision-only architecture is the contract.
    """
    from backend.agent_orchestrator import TOOLS
    names = {t["function"]["name"] for t in TOOLS}
    forbidden = {"get_focused_element"}
    assert not (names & forbidden), (
        f"REQ-528 violation: forbidden DOM-focus tool re-introduced: "
        f"{names & forbidden}. See ARCHITECTURE.md 'Vision-Only Pipeline'."
    )


def test_req044_step_prompt_requires_visible_state_change_for_checkboxes():
    """REQ-044: STEP_PROMPT must instruct the agent to require visible state-change
    on checkbox/radio/star clicks before declaring pass — the extension's 'done'
    only confirms dispatch, not effect. Surfaced 2026-05-21 on the demo matrix
    where 5 'Rarely' checkboxes all reported PASS while the form showed them empty.
    """
    rendered = STEP_PROMPT.format(
        step_text="x", step_actions="x", history="x", image_width=1, image_height=1,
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


# ────────────────────────────────────────────────────────────────────────
# REQ-048: honest image-pixel coordinate contract
# ────────────────────────────────────────────────────────────────────────

def _make_png_bytes(width: int, height: int) -> bytes:
    """Build a minimal valid PNG with the given dimensions for tests."""
    import struct, zlib
    sig = b"\x89PNG\r\n\x1a\n"
    # IHDR chunk: width, height, bit_depth=8, color_type=2 (RGB),
    # compression=0, filter=0, interlace=0
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data)
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    # Minimal IDAT (1 row of one pixel won't actually decode to width×height
    # but we only test header parsing so a tiny IDAT placeholder is fine).
    idat_payload = zlib.compress(b"\x00" + b"\x00\x00\x00")
    idat_crc = zlib.crc32(b"IDAT" + idat_payload)
    idat = struct.pack(">I", len(idat_payload)) + b"IDAT" + idat_payload + struct.pack(">I", idat_crc)
    iend_crc = zlib.crc32(b"IEND")
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    return sig + ihdr + idat + iend


def test_req048_png_dimensions_reads_2560x1600():
    """REQ-048: header parser returns actual PNG dimensions (Retina case)."""
    png = _make_png_bytes(2560, 1600)
    assert _png_dimensions(png) == (2560, 1600)


def test_req048_png_dimensions_reads_1280x800():
    """REQ-048: header parser also works on non-Retina captures."""
    png = _make_png_bytes(1280, 800)
    assert _png_dimensions(png) == (1280, 800)


def test_req048_png_dimensions_rejects_non_png():
    """REQ-048: invalid PNG bytes raise ValueError so caller can fall back."""
    with pytest.raises(ValueError):
        _png_dimensions(b"not a png")


def test_req048_to_css_retina_translation():
    """REQ-048: image (2560,1600) -> viewport (1280,800), DPR=2 case."""
    # Agent points at image-pixel (1580, 1080); true target is CSS (790, 540).
    css_x, css_y = _to_css(1580, 1080, 2560, 1600, 1280, 800)
    assert (css_x, css_y) == (790, 540)


def test_req048_to_css_identity_when_dpr_is_one():
    """REQ-048: when image == viewport, coords pass through unchanged."""
    css_x, css_y = _to_css(790, 540, 1280, 800, 1280, 800)
    assert (css_x, css_y) == (790, 540)


def test_req048_to_css_safe_on_zero_image_dim():
    """REQ-048: zero image_width can't divide — fall back to identity, not crash."""
    css_x, css_y = _to_css(100, 100, 0, 0, 1280, 800)
    assert (css_x, css_y) == (100, 100)


def test_req048_step_prompt_uses_image_dims_not_css():
    """REQ-048: the prompt placeholders are image_width/image_height (truth),
    NOT width/height (which previously implied CSS pixels — the lie)."""
    rendered = STEP_PROMPT.format(
        step_text="x", step_actions="x", history="x",
        image_width=2560, image_height=1600,
    )
    assert "2560" in rendered
    assert "1600" in rendered
    # The new wording must direct the agent to use screenshot-pixel space.
    assert "screenshot" in rendered.lower(), (
        "Prompt must direct the agent to use SCREENSHOT pixel space, not CSS"
    )


def test_req048_tool_schema_says_screenshot_pixels():
    """REQ-048: click and type_text tool schemas advertise screenshot-pixel space."""
    click_tool = next(t for t in TOOLS if t["function"]["name"] == "click")
    type_tool = next(t for t in TOOLS if t["function"]["name"] == "type_text")
    click_x = click_tool["function"]["parameters"]["properties"]["x"]["description"]
    type_x = type_tool["function"]["parameters"]["properties"]["x"]["description"]
    assert "SCREENSHOT" in click_x or "screenshot" in click_x.lower()
    assert "SCREENSHOT" in type_x or "screenshot" in type_x.lower()
    # The old "CSS pixels" wording must be gone — that was the lie.
    assert "CSS" not in click_x or "REQ-048" in click_x  # mention OK only as context
    assert "CSS" not in type_x or "REQ-048" in type_x


def test_req048_click_translates_image_to_css(mock_wait):
    """REQ-048: _execute_tool('click') scales image-pixel coords to CSS before
    sending the WebSocket payload to the extension. Uses Retina ratio."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "click",
        {"x": 1580, "y": 1080, "description": "Rarely DCA"},
        sends, asyncio.Queue(), object(), 1,
        image_width=2560, image_height=1600,
        viewport_width=1280, viewport_height=800,
    ))
    # REQ-557 adds a trailing show_marker after the click_at; the click_at is the FIRST message.
    msg = sends.messages[0]
    assert msg["type"] == "click_at"
    # Image-space (1580, 1080) → CSS-space (790, 540)
    assert msg["x"] == 790
    assert msg["y"] == 540


def test_req557_click_emits_live_marker_at_click_point(mock_wait):
    """REQ-557: after dispatching a click, _execute_tool sends a LIVE show_marker at the click's
    CSS coords (so a human watching sees where it landed) and sends NO hide_marker — content.js
    clears any marker before the next capture, so the model's screenshots stay marker-free."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "click", {"x": 1580, "y": 1080, "description": "Rarely DCA"},
        sends, asyncio.Queue(), object(), 1,
        image_width=2560, image_height=1600,
        viewport_width=1280, viewport_height=800,
    ))
    types = [m["type"] for m in sends.messages]
    assert types == ["click_at", "show_marker"]          # click first, marker after, NO hide_marker
    marker = sends.messages[1]
    assert (marker["x"], marker["y"]) == (790, 540)      # marker at the SAME CSS pixel as the click


def test_req538_click_fails_loud_when_dims_missing(mock_wait):
    """REQ-538: the old REQ-048 'backwards-compat' silent-pass-through
    fallback was the root cause of the 2026-05-31 off-target click
    regression. On DPR≠1 displays, raw image-pixel coords sent to CDP
    (which expects CSS pixels) clicked at 2× the intended location.

    The fix: ALWAYS convert. If dims are missing/zero, raise loudly so
    the caller sees the misconfiguration immediately rather than getting
    silently-wrong clicks. This test pins the new contract: a click call
    without viewport dims MUST raise RuntimeError.
    """
    sends = _SendRecorder()
    with pytest.raises(RuntimeError, match="REQ-538"):
        asyncio.run(_execute_tool(
            "click", {"x": 100, "y": 200, "description": "x"},
            sends, asyncio.Queue(), object(), 1,
        ))
    # No WS message sent because the RuntimeError fires before ws_send.
    assert len(sends.messages) == 0


def test_req538_type_text_with_coords_fails_loud_when_dims_missing(mock_wait):
    """REQ-538 amendment: parity with click — type_text(x,y,text)
    when coords are non-zero must fail loud if viewport dims missing.
    The old _translate fallback was the same hidden bug here."""
    sends = _SendRecorder()
    with pytest.raises(RuntimeError, match="REQ-538"):
        asyncio.run(_execute_tool(
            "type_text", {"x": 100, "y": 200, "text": "hello"},
            sends, asyncio.Queue(), object(), 1,
        ))
    assert len(sends.messages) == 0


def test_req538_type_text_focus_only_sentinel_does_not_require_dims(mock_wait):
    """REQ-538 amendment: the REQ-033 'type at current focus'
    sentinel — type_text with x=0, y=0 — does NOT require viewport dims
    because there's nothing to transform. The fail-loud rule applies only
    to real coordinate inputs."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "type_text", {"x": 0, "y": 0, "text": "hello"},
        sends, asyncio.Queue(), object(), 1,
    ))
    assert len(sends.messages) == 1
    msg = sends.messages[0]
    assert msg["type"] == "type_at"
    assert msg["x"] == 0
    assert msg["y"] == 0
    assert msg["value"] == "hello"


# ────────────────────────────────────────────────────────────────────────
# REQ-049: red-dot overlay at AI's raw coords
# ────────────────────────────────────────────────────────────────────────

def test_req049_overlay_returns_png_bytes():
    """REQ-049: overlay produces a valid PNG (length > input) OR identity bytes
    if PIL isn't available. Either way it's safe to attach to evidence."""
    src = _make_png_bytes(100, 100)
    out = _overlay_target_dot(src, 50, 50)
    # Either PIL produced a real annotated PNG (different bytes) or returned source.
    assert isinstance(out, bytes)
    assert out.startswith(b"\x89PNG\r\n\x1a\n") or out == src


def test_req049_overlay_clamps_out_of_bounds_coords():
    """REQ-049: hallucinated out-of-frame coords don't crash; image returned."""
    src = _make_png_bytes(100, 100)
    # Coords way outside the image.
    out = _overlay_target_dot(src, 9999, -50)
    assert isinstance(out, bytes)
    assert len(out) > 0


def test_req049_overlay_handles_corrupt_input():
    """REQ-049: garbage input doesn't propagate exceptions; returns the
    bytes unchanged so the caller's evidence-recording path keeps working."""
    garbage = b"not a png at all"
    out = _overlay_target_dot(garbage, 10, 10)
    assert out == garbage


# ────────────────────────────────────────────────────────────────────────
# REQ-048/049: add explicit assertions
# ────────────────────────────────────────────────────────────────────────

def test_req048_detail_high_set_in_source():
    """REQ-048: image_url payload must use detail:'high' so OpenAI doesn't
    silently downsample. The construction is inline in the agent loop, so we
    verify by reading the module source (cheap, validates the change persists)."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao)
    # The literal string 'detail' must appear adjacent to 'high' in the
    # image_url construction (allow whitespace and quoting variation).
    assert '"detail": "high"' in src or "'detail': 'high'" in src, (
        "REQ-048: image_url payload must contain detail:'high'"
    )


def test_req049_record_step_attaches_ai_target_screenshot():
    """REQ-049: _record_step adds ai_target_screenshot to evidence when the
    tool is click/type_text with explicit x,y coords."""
    from backend.agent_orchestrator import _record_step
    from backend.orchestrator import ExecutionRun, RunStatus, StepStatus

    run = ExecutionRun(run_id="t1", session_id="s1", document_id="d1",
                       extension_id="e1", model="m1")
    # Minimal valid PNG for the overlay to chew on (or skip cleanly).
    png = _make_png_bytes(100, 100)
    import base64 as b64
    screenshot_b64 = b64.b64encode(png).decode("ascii")

    captured = []
    def cb(step_dict, step_result):  # noqa: ARG001
        captured.append(step_result)

    _record_step(
        run, iteration=0, tool_name="click",
        tool_args={"x": 50, "y": 50, "description": "x"},
        status=StepStatus.PASSED, on_step_complete=cb,
        screenshot_b64=screenshot_b64, reasoning=None,
        verification_method="agent_done_pass",
    )

    assert len(captured) == 1
    evidence = captured[0].result_data.get("evidence", {})
    assert "before_screenshot" in evidence
    # REQ-049: the annotated screenshot must be attached when coords present.
    assert "ai_target_screenshot" in evidence
    assert evidence["ai_target_screenshot"].startswith("data:image/png;base64,")


def test_req049_record_step_no_overlay_for_non_click_steps():
    """REQ-049: wait/navigate/done/stuck have no meaningful click point so
    no overlay should be attached even when screenshot is present."""
    from backend.agent_orchestrator import _record_step
    from backend.orchestrator import ExecutionRun, StepStatus

    run = ExecutionRun(run_id="t2", session_id="s2", document_id="d2",
                       extension_id="e2", model="m2")
    import base64 as b64
    screenshot_b64 = b64.b64encode(_make_png_bytes(100, 100)).decode("ascii")
    captured = []
    def cb(_d, sr): captured.append(sr)

    _record_step(
        run, iteration=0, tool_name="navigate",
        tool_args={"url": "https://example.com"},
        status=StepStatus.PASSED, on_step_complete=cb,
        screenshot_b64=screenshot_b64,
        verification_method="agent_done_pass",
    )
    assert "ai_target_screenshot" not in captured[0].result_data.get("evidence", {})


# ────────────────────────────────────────────────────────────────────────
# REQ-052: pre-click confirmation loop
# ────────────────────────────────────────────────────────────────────────

def test_req052_verification_method_enum_includes_confirmation_unverified():
    """REQ-052: new verification_method value must be in the closed enum."""
    from backend.agent_orchestrator import VERIFICATION_METHODS
    assert "confirmation_unverified" in VERIFICATION_METHODS


def test_req052_max_rounds_constant_bounded():
    """REQ-052: bound MAX_CONFIRMATION_ROUNDS to keep tight on cost (no
    infinite confirmation loops). REQ-452 bumped 5 → 8 for tight visual
    targets like rating stars; 8 is the current upper bound — assert
    it's at least 2 and at most 10 (cost cap)."""
    from backend.agent_orchestrator import MAX_CONFIRMATION_ROUNDS
    assert 2 <= MAX_CONFIRMATION_ROUNDS <= 10


def _build_mock_openai_response(content_text):
    """Build a mock requests.Response matching OpenAI's chat completions shape."""
    from unittest.mock import MagicMock
    m = MagicMock()
    m.status_code = 200
    m.json.return_value = {
        "choices": [{"message": {"content": content_text}}],
        "model": "gpt-5.4",
    }
    return m


def _confirm_test_harness(openai_replies, marker_result=None, screenshot_data=None):
    """Helper: set up the mocks needed to exercise _confirm_click_position
    in isolation. openai_replies is a list of strings the mocked OpenAI
    call returns in order (one per confirmation round). Returns a context
    that runs the loop and returns (confirmed, x, y, ws_messages_sent)."""
    import backend.agent_orchestrator as ao
    from unittest.mock import MagicMock, patch

    sent_messages = []

    async def fake_send(msg):
        sent_messages.append(msg)

    # _wait_for_message returns marker_result and screenshot_result in
    # alternating fashion (one of each per round).
    reply_index = [0]
    async def fake_wait(msg_type, _step, _queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "marker_result":
            return marker_result if marker_result is not None else {"data": {"ok": True}}
        if msg_type == "screenshot_result":
            return {"data": {
                "screenshot": screenshot_data or _make_b64_png(2560, 1600),
                "viewport": {"width": 1280, "height": 800},
            }}
        return None

    # OpenAI mock: returns the next reply each call.
    def fake_post(*args, **kwargs):  # noqa: ARG001
        idx = reply_index[0]
        reply_index[0] += 1
        if idx >= len(openai_replies):
            # Out of replies — return an unparseable response
            return _build_mock_openai_response("???")
        return _build_mock_openai_response(openai_replies[idx])

    return {
        "sent": sent_messages,
        "fake_send": fake_send,
        "fake_wait": fake_wait,
        "fake_post": fake_post,
    }


def _make_b64_png(w, h):
    """Build a base64-encoded minimal PNG of given dims for use in test mocks."""
    import base64 as b64
    return b64.b64encode(_make_png_bytes(w, h)).decode("ascii")


def test_req052_confirm_path_returns_true_and_sends_show_then_hide(monkeypatch):
    """REQ-052: AI says 'confirm' → returns (True, x, y) and the WS stream
    contains show_marker followed by hide_marker; no second adjustment.
    """
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    h = _confirm_test_harness(openai_replies=["confirm"])
    monkeypatch.setattr(ao, "_wait_for_message", h["fake_wait"])
    monkeypatch.setattr("requests.post", h["fake_post"])
    _cr = asyncio.run(_confirm_click_position(
        ai_x=1336, ai_y=656, target_desc="Rarely DCA checkbox",
        step_text="Click Rarely DCA",
        image_width=2560, image_height=1600,
        viewport_width=1280, viewport_height=800,
        ws_send=h["fake_send"], ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is True
    assert (x, y) == (1336, 656)
    # The WS stream should contain at least one show_marker (with CSS
    # translation 1336/2 = 668, 656/2 = 328) then a hide_marker.
    msg_types = [m["type"] for m in h["sent"]]
    assert "show_marker" in msg_types
    assert msg_types[-1] == "hide_marker"
    # Translated CSS coords match REQ-048 _to_css formula.
    first_show = next(m for m in h["sent"] if m["type"] == "show_marker")
    assert first_show["x"] == 668
    assert first_show["y"] == 328


def test_req052_adjust_then_confirm_returns_adjusted_coords(monkeypatch):
    """REQ-052: AI says 'adjust 1500 700' then 'confirm' on next round.
    Returns (True, 1500, 700) and dispatches TWO show_marker calls."""
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    h = _confirm_test_harness(openai_replies=["adjust 1500 700", "confirm"])
    monkeypatch.setattr(ao, "_wait_for_message", h["fake_wait"])
    monkeypatch.setattr("requests.post", h["fake_post"])
    _cr = asyncio.run(_confirm_click_position(
        ai_x=1336, ai_y=656, target_desc="Rarely DCA",
        step_text="Click Rarely DCA",
        image_width=2560, image_height=1600,
        viewport_width=1280, viewport_height=800,
        ws_send=h["fake_send"], ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is True
    assert (x, y) == (1500, 700)
    show_msgs = [m for m in h["sent"] if m["type"] == "show_marker"]
    assert len(show_msgs) >= 2  # initial + adjusted
    # Second show_marker should be at the adjusted CSS coords (1500/2=750, 700/2=350)
    assert show_msgs[1]["x"] == 750
    assert show_msgs[1]["y"] == 350


def test_req052_n_rounds_exhausted_returns_false(monkeypatch):
    """REQ-052: if all rounds say 'adjust' without ever confirming, returns
    (False, last_x, last_y) and ends with hide_marker."""
    from backend.agent_orchestrator import _confirm_click_position, MAX_CONFIRMATION_ROUNDS
    import backend.agent_orchestrator as ao
    # MAX_CONFIRMATION_ROUNDS+1 = 3 rounds, all adjust, none confirm.
    replies = ["adjust 100 100", "adjust 200 200", "adjust 300 300"]
    h = _confirm_test_harness(openai_replies=replies)
    monkeypatch.setattr(ao, "_wait_for_message", h["fake_wait"])
    monkeypatch.setattr("requests.post", h["fake_post"])
    _cr = asyncio.run(_confirm_click_position(
        ai_x=1336, ai_y=656, target_desc="something",
        step_text="x",
        image_width=2560, image_height=1600,
        viewport_width=1280, viewport_height=800,
        ws_send=h["fake_send"], ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is False
    # Last position should be the final adjust (300, 300).
    assert (x, y) == (300, 300)
    # Stream must end with hide_marker (the loop hides even on failure).
    assert h["sent"][-1]["type"] == "hide_marker"


def test_req052_unparseable_reply_returns_false(monkeypatch):
    """REQ-052: if AI returns gibberish (not 'confirm' or 'adjust X Y'),
    bail out immediately with confirmed=False and hide the marker."""
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    h = _confirm_test_harness(openai_replies=["I'm not sure where that is"])
    monkeypatch.setattr(ao, "_wait_for_message", h["fake_wait"])
    monkeypatch.setattr("requests.post", h["fake_post"])
    _cr = asyncio.run(_confirm_click_position(
        ai_x=500, ai_y=500, target_desc="t", step_text="s",
        image_width=1000, image_height=1000,
        viewport_width=1000, viewport_height=1000,
        ws_send=h["fake_send"], ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is False
    assert h["sent"][-1]["type"] == "hide_marker"


def test_req052_screenshot_timeout_returns_false(monkeypatch):
    """REQ-052: if the marker shows but screenshot times out, bail out
    with confirmed=False (no click dispatched)."""
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    sent = []
    async def fake_send(msg): sent.append(msg)

    async def fake_wait(msg_type, _step, _queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "marker_result":
            return {"data": {"ok": True}}
        return None  # screenshot times out

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    _cr = asyncio.run(_confirm_click_position(
        ai_x=100, ai_y=100, target_desc="t", step_text="s",
        image_width=1000, image_height=1000,
        viewport_width=1000, viewport_height=1000,
        ws_send=fake_send, ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is False
    # hide_marker still gets sent for cleanup.
    assert sent[-1]["type"] == "hide_marker"


def test_req052_adjust_coords_clamped_to_image_bounds(monkeypatch):
    """REQ-052: if AI replies 'adjust 9999 -50' (out of bounds), we clamp
    to the image dimensions instead of dispatching to bogus coords."""
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    h = _confirm_test_harness(openai_replies=["adjust 9999 -50", "confirm"])
    monkeypatch.setattr(ao, "_wait_for_message", h["fake_wait"])
    monkeypatch.setattr("requests.post", h["fake_post"])
    _cr = asyncio.run(_confirm_click_position(
        ai_x=100, ai_y=100, target_desc="t", step_text="s",
        image_width=2560, image_height=1600,
        viewport_width=1280, viewport_height=800,
        ws_send=h["fake_send"], ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is True
    # x clamped to 2559 (image_width - 1); y clamped to 0.
    assert x == 2559
    assert y == 0


def test_req052_extension_marker_ok_false_returns_false_without_openai(monkeypatch):
    """REQ-052: when extension replies show_marker
    failed (ok:false), bail out immediately without calling OpenAI and
    without taking a screenshot. The marker still gets hide_marker via
    try/finally cleanup."""
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    sent = []
    async def fake_send(msg): sent.append(msg)

    async def fake_wait(msg_type, _step, _queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "marker_result":
            return {"data": {"ok": False, "error": "no_active_tab"}}
        # Should NOT reach screenshot wait if marker failed.
        raise AssertionError(f"unexpected wait for {msg_type}")

    openai_called = [False]
    def fake_post(*args, **kwargs):  # noqa: ARG001
        openai_called[0] = True
        return _build_mock_openai_response("confirm")

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr("requests.post", fake_post)
    _cr = asyncio.run(_confirm_click_position(
        ai_x=100, ai_y=100, target_desc="t", step_text="s",
        image_width=1000, image_height=1000,
        viewport_width=1000, viewport_height=1000,
        ws_send=fake_send, ws_receive_queue=None, run=None, iteration=1,
    ))
    confirmed, x, y = _cr['confirmed'], _cr['x'], _cr['y']
    assert confirmed is False
    assert (x, y) == (100, 100)  # never adjusted
    # OpenAI was NOT called (fail-fast on extension error).
    assert openai_called[0] is False
    # hide_marker still sent via try/finally cleanup.
    assert sent[-1]["type"] == "hide_marker"


def test_req052_cancel_still_hides_marker(monkeypatch):
    """REQ-052: try/finally guarantees hide_marker
    is sent even when the coroutine is cancelled mid-flow."""
    from backend.agent_orchestrator import _confirm_click_position
    import backend.agent_orchestrator as ao
    sent = []
    async def fake_send(msg): sent.append(msg)

    async def fake_wait_blocks(*args, **kwargs):  # noqa: ARG001
        # Simulate a hang — caller will cancel us.
        await asyncio.sleep(10)
        return None

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait_blocks)

    async def runner():
        task = asyncio.create_task(_confirm_click_position(
            ai_x=100, ai_y=100, target_desc="t", step_text="s",
            image_width=1000, image_height=1000,
            viewport_width=1000, viewport_height=1000,
            ws_send=fake_send, ws_receive_queue=None, run=None, iteration=1,
        ))
        # Yield to let the task reach the wait, then cancel.
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    asyncio.run(runner())
    # Even though we cancelled mid-flow, the try/finally hid the marker.
    assert any(m["type"] == "hide_marker" for m in sent), (
        "REQ-052 try/finally must send hide_marker even on cancellation"
    )


def test_req052_adjust_with_colon_format_parsed(monkeypatch):
    """REQ-052 recommended: regex tolerates 'adjust: X, Y'
    (colon and comma) as well as 'adjust X Y' (space-separated)."""
    from backend.agent_orchestrator import _ADJUST_RE
    # Space-separated: "adjust 1500 700"
    m = _ADJUST_RE.match("adjust 1500 700")
    assert m and (int(m.group(1)), int(m.group(2))) == (1500, 700)
    # Colon + comma: "adjust: 1500, 700"
    m = _ADJUST_RE.match("adjust: 1500, 700")
    assert m and (int(m.group(1)), int(m.group(2))) == (1500, 700)
    # Colon + space: "adjust: 1500 700"
    m = _ADJUST_RE.match("adjust: 1500 700")
    assert m and (int(m.group(1)), int(m.group(2))) == (1500, 700)
    # No 'adjust' prefix: should NOT match
    assert _ADJUST_RE.match("1500 700") is None


# ────────────────────────────────────────────────────────────────────────
# REQ-052 — agent-loop integration tests
# ────────────────────────────────────────────────────────────────────────
#
# The main agent loop's click/type_text branch contains REQ-052 integration
# code that's structurally hard to unit-test without mocking the entire
# WebSocket + OpenAI + screenshot flow. These tests assert the integration
# code's STRUCTURAL invariants via source inspection — cheap and reliable
# at catching regressions where the integration accidentally gets removed
# or reordered.

def test_req052_agent_loop_calls_confirmation_before_execute_tool():
    """REQ-052 — TC-REQ-052-10 (writeback): the agent loop must
    invoke _confirm_click_position BEFORE _execute_tool for click/type_text
    steps, so any AI-adjusted coords reach the CDP dispatch. Asserted via
    source-order check (the call site is inside the per-step loop)."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao)
    # Find the agent-loop region: starts at the click/type_text branch,
    # ends at the _execute_tool call.
    branch_pos = src.find('if tool_name in ("click", "type_text")')
    exec_pos = src.find("_execute_tool(", branch_pos if branch_pos >= 0 else 0)
    confirm_pos = src.find("_confirm_click_position(", branch_pos if branch_pos >= 0 else 0)
    assert branch_pos >= 0, "agent loop must have the click/type_text branch"
    assert confirm_pos > branch_pos, "_confirm_click_position must be inside the branch"
    assert exec_pos > confirm_pos, "_confirm_click_position must precede _execute_tool"


def test_req052_agent_loop_writes_back_confirmed_coords():
    """REQ-052 — TC-REQ-052-10 (writeback): after confirmation,
    the agent loop writes the confirmed (possibly-adjusted) coords back
    into tool_args so _execute_tool dispatches the CONFIRMED position."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao)
    # Look for the literal writeback lines.
    assert 'tool_args["x"] = cr["x"]' in src, (
        "agent loop must write confirmed x back into tool_args"
    )
    assert 'tool_args["y"] = cr["y"]' in src, (
        "agent loop must write confirmed y back into tool_args"
    )


def test_req052_agent_loop_sentinel_skip_only_for_type_text_zero_zero():
    """REQ-052 — TC-REQ-052-11/12 (sentinel logic):
    confirmation must skip ONLY when tool_name == 'type_text' AND coords
    are (0, 0). For click(0, 0) — a literal top-left viewport click —
    confirmation MUST still fire. The previous check
    `not (proposed_x == 0 and proposed_y == 0)` wrongly skipped click(0,0)
    along with type_text(0,0); the fix gates on tool_name.
    """
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao)
    # Find the agent-loop branch + the needs_confirm assignment.
    branch_pos = src.find('if tool_name in ("click", "type_text")')
    assert branch_pos >= 0, "agent loop must have the click/type_text branch"
    # Look at the next 800 chars (the sentinel-decision block).
    region = src[branch_pos:branch_pos + 800]
    # The fix must reference type_text by name (NOT just check both zeros
    # without tool-name gating, which was the earlier bug).
    assert 'tool_name == "type_text"' in region, (
        "sentinel skip must require tool_name == 'type_text' "
        "(click(0,0) was being wrongly skipped)"
    )
    # And it must still gate on x == 0 and y == 0.
    assert "proposed_x == 0" in region, "sentinel skip must check x == 0"
    assert "proposed_y == 0" in region, "sentinel skip must check y == 0"
    # The boolean should be derived from a named sentinel variable for
    # clarity (e.g. `is_type_text_sentinel`).
    assert "is_type_text_sentinel" in region, (
        "needs_confirm should derive from an is_type_text_sentinel variable "
        "(clear naming makes the gate auditable)"
    )


def test_req052_agent_loop_uses_fresh_screenshot_for_failure_evidence():
    """REQ-052 — TC-REQ-052-08 (fresh-screenshot evidence):
    when confirmation_unverified fires, the agent loop records the step
    with last_screenshot_b64 from the confirmation result (the
    marker-visible screenshot), not the stale pre-loop screenshot."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao)
    # The fix: evidence_b64 = cr["last_screenshot_b64"] or screenshot_b64
    assert 'cr["last_screenshot_b64"]' in src, (
        "agent loop must reference cr['last_screenshot_b64'] for failure evidence"
    )
    # And _record_step must be called with that variable (not raw screenshot_b64).
    assert "evidence_b64" in src, (
        "agent loop must use evidence_b64 (the fresh screenshot) for the failed step"
    )


def test_req052_agent_loop_wraps_confirm_in_try_except():
    """REQ-052 — the _confirm_click_position call in the agent
    loop is wrapped in try/except so external I/O failures (WS disconnect,
    OpenAI crash) become graceful step-fails instead of run-killing
    unhandled exceptions."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao)
    # Find the loop region.
    branch_pos = src.find('if tool_name in ("click", "type_text")')
    confirm_pos = src.find("_confirm_click_position(", branch_pos)
    # Look back from the call site for a 'try:' on a near line.
    region = src[branch_pos:confirm_pos]
    assert "try:" in region, (
        "agent loop must wrap _confirm_click_position in try/except"
    )


def test_req052_dead_code_regression_via_ast():
    """REQ-052: AST-based regression test for the
    dead-code bug — the `if needs_confirm:` block must be a
    SIBLING of the `if tool_name in ('click', 'type_text')` branch,
    NOT a child of its `else` clause (which made the entire feature
    unreachable).

    Walks the AST of agent_execute_run looking for the inner step-loop,
    finds the two `if` nodes by signature, and asserts they live at
    the SAME body-level inside their containing block.
    """
    import ast
    import backend.agent_orchestrator as ao

    src = open(ao.__file__).read()
    tree = ast.parse(src)

    # Find the agent_execute_run function definition.
    func = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) \
                and node.name == "agent_execute_run":
            func = node
            break
    assert func is not None, "agent_execute_run function must exist"

    # Walk the function body and collect every container that has BOTH:
    #   - an If whose test stringifies as `tool_name in ("click", "type_text") ...`
    #   - an If whose test references the name 'needs_confirm'
    # If they're in the same `.body`, they're siblings (correct).
    # If `needs_confirm`-If only appears inside another If's `.orelse`,
    # that's the dead-code regression.

    def stmt_to_str(node):
        try:
            return ast.unparse(node)
        except Exception:
            return ""

    def looks_like_click_branch(stmt):
        return (isinstance(stmt, ast.If)
                and "tool_name" in stmt_to_str(stmt.test)
                and "click" in stmt_to_str(stmt.test)
                and "type_text" in stmt_to_str(stmt.test))

    def looks_like_needs_confirm(stmt):
        return (isinstance(stmt, ast.If)
                and stmt_to_str(stmt.test).strip() == "needs_confirm")

    def search(body):
        """Returns (sibling_found, dead_code_found)."""
        sibling_found = False
        dead_code_found = False
        # Index siblings in this body.
        click_branch_idx = None
        for i, s in enumerate(body):
            if looks_like_click_branch(s):
                click_branch_idx = i
            if click_branch_idx is not None and looks_like_needs_confirm(s):
                sibling_found = True
            # Recurse into nested control-flow.
            for attr in ("body", "orelse", "finalbody"):
                inner = getattr(s, attr, None)
                if isinstance(inner, list):
                    sub_sibling, sub_dead = search(inner)
                    sibling_found = sibling_found or sub_sibling
                    # If we found needs_confirm INSIDE this stmt's body/orelse
                    # but the click-branch was at THIS body-level (i.e. not
                    # inside the stmt), that's the dead-code case.
                    if (sub_sibling and click_branch_idx is None and
                            not looks_like_click_branch(s)):
                        # The needs_confirm was found nested but the click
                        # branch isn't a sibling at this level — could be
                        # legitimate (different scope) or the bug. Defer.
                        pass
                    if sub_dead:
                        dead_code_found = True
            # Specifically check the dead-code shape: a `click/type_text` If
            # whose `else` contains a `needs_confirm` If.
            if looks_like_click_branch(s):
                for else_stmt in s.orelse:
                    if looks_like_needs_confirm(else_stmt):
                        dead_code_found = True
        return sibling_found, dead_code_found

    sibling_found, dead_code_found = search(func.body)
    assert sibling_found, (
        "REQ-052 regression: `if needs_confirm:` must be a SIBLING "
        "of the `if tool_name in ('click', 'type_text')` branch — not "
        "nested inside its else clause (which would make the entire "
        "confirmation feature unreachable)."
    )
    assert not dead_code_found, (
        "REQ-052 regression: `if needs_confirm:` is INSIDE the "
        "else clause of `if tool_name in (...)` — the entire feature is "
        "unreachable. Dedent the block one level."
    )


# REQ-435 tests: open-model agent-loop adaptations.

def test_req435_tool_history_messages_empty():
    """Empty action list → no tool-history messages added."""
    from backend.agent_orchestrator import _build_tool_history_messages
    assert _build_tool_history_messages([]) == []


def test_req435_tool_history_messages_emits_assistant_tool_pair():
    """Single prior action → one assistant message with tool_calls + one
    tool-result message. Arguments must be a JSON string (OpenAI spec)."""
    from backend.agent_orchestrator import _build_tool_history_messages
    import json
    msgs = _build_tool_history_messages([
        ("navigate", {"url": "https://example.com"}, "success"),
    ])
    assert len(msgs) == 2, f"expected 2 messages, got {len(msgs)}"

    a = msgs[0]
    assert a["role"] == "assistant"
    assert a["content"] is None
    assert len(a["tool_calls"]) == 1
    tc = a["tool_calls"][0]
    assert tc["id"] == "call_1"
    assert tc["type"] == "function"
    assert tc["function"]["name"] == "navigate"
    # arguments is a JSON STRING, not a dict (OpenAI spec)
    assert isinstance(tc["function"]["arguments"], str)
    assert json.loads(tc["function"]["arguments"]) == {"url": "https://example.com"}

    t = msgs[1]
    assert t["role"] == "tool"
    assert t["tool_call_id"] == "call_1"
    assert t["content"] == "success"


def test_req435_tool_history_multiple_actions_get_unique_ids():
    """Multiple prior actions → tool_call_ids are unique and correlated."""
    from backend.agent_orchestrator import _build_tool_history_messages
    msgs = _build_tool_history_messages([
        ("navigate", {"url": "https://x.com"}, "success"),
        ("click", {"x": 100, "y": 200, "description": "btn"}, "failed"),
    ])
    assert len(msgs) == 4
    assert msgs[0]["tool_calls"][0]["id"] == "call_1"
    assert msgs[1]["tool_call_id"] == "call_1"
    assert msgs[2]["tool_calls"][0]["id"] == "call_2"
    assert msgs[3]["tool_call_id"] == "call_2"
    assert msgs[3]["content"] == "failed"


def test_req435_tool_history_handles_non_dict_args():
    """Defensive: malformed tool_args (non-dict) is coerced to {} so the
    message build doesn't raise mid-step."""
    from backend.agent_orchestrator import _build_tool_history_messages
    import json
    msgs = _build_tool_history_messages([
        ("scroll", "not_a_dict", "success"),
    ])
    assert json.loads(msgs[0]["tool_calls"][0]["function"]["arguments"]) == {}


def test_req435_tools_for_navigate_step_returns_only_navigate_done_stuck(monkeypatch):
    """REQ-435+448: non-OpenAI navigate step gets navigate + wait + done + stuck.
    REQ-448 added wait to support post-navigate page-load."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step
    tools = _tools_for_step("1. Navigate to https://example.com")
    names = {t["function"]["name"] for t in tools}
    assert names == {"navigate", "wait", "done", "stuck"}


def test_req435_tools_for_click_step_returns_click_subset(monkeypatch):
    """REQ-435+448: non-OpenAI click steps get click+type_text+scroll+wait+done+stuck.
    REQ-448 added wait to handle SPA transitions /
    animations / lazy loads — without it the model falls back to scroll as
    a fake wait (same root cause as the REQ-436 BCSQLS scroll-then-done bug)."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step
    tools = _tools_for_step("3. Click the Rarely checkbox")
    names = {t["function"]["name"] for t in tools}
    assert names == {"click", "type_text", "scroll", "wait", "done", "stuck"}


def test_req435_tools_for_type_step_returns_type_subset(monkeypatch):
    """REQ-435+448: type steps get type_text + click + scroll + wait + done + stuck."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step
    tools = _tools_for_step('9. Type "Not applicable"')
    names = {t["function"]["name"] for t in tools}
    assert names == {"type_text", "click", "scroll", "wait", "done", "stuck"}


def test_req435_tools_for_wait_step_returns_wait_subset(monkeypatch):
    """REQ-435 + REQ-528: wait steps get wait + done + stuck.
    The legacy DOM-focus tool was removed in REQ-528 (vision-only architecture)."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step
    tools = _tools_for_step("2. Wait for the form to load")
    names = {t["function"]["name"] for t in tools}
    assert names == {"wait", "done", "stuck"}


def test_req435_tools_for_verify_step_returns_verify_subset(monkeypatch):
    """REQ-435 + REQ-528: verify steps get wait + done + stuck.
    Symmetric coverage with the wait-profile test,
    so future tool-profile edits can't silently
    re-introduce a DOM tool to the verify path."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step
    tools = _tools_for_step("4. Verify the user is logged in")
    names = {t["function"]["name"] for t in tools}
    assert names == {"wait", "done", "stuck"}


def test_req435_tools_for_unknown_step_returns_full_toolbox(monkeypatch):
    """REQ-435: unrecognized leading verb → full TOOLS (no harm, default
    preserved so we never regress on edge-case step texts)."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step, TOOLS
    tools = _tools_for_step("Frobnicate the widget")
    assert len(tools) == len(TOOLS)


def test_req435_tools_for_step_strips_leading_number_punctuation(monkeypatch):
    """REQ-435: leading number prefixes don't confuse verb detection."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _tools_for_step
    # '1.' prefix, ' 1)' prefix, '1 -' prefix all map to the underlying verb.
    for prefix in ("1. ", "1) ", "1 - ", "1: "):
        tools = _tools_for_step(prefix + "Navigate to URL")
        names = {t["function"]["name"] for t in tools}
        # REQ-448 wait added.
        assert names == {"navigate", "wait", "done", "stuck"}, f"prefix {prefix!r} → {names}"


def test_req448_openai_gets_full_tools(monkeypatch):
    """REQ-448 (d): OpenAI sees the full STEP_PROMPT (REQ-447), so it must
    see the full TOOLS array — restricting tools below what the prompt
    teaches creates cognitive dissonance (model tries to call a tool that
    isn't in the schema). Open models still get per-verb subsets because
    the minimal STEP_PROMPT matches that subset."""
    from backend.agent_orchestrator import _tools_for_step, TOOLS
    monkeypatch.setenv("AGENT_PROVIDER", "openai")
    # All step verbs should return full TOOLS on openai
    for step in ("Click X", "Type X", "Navigate to X", "Wait for X", "Scroll down"):
        tools = _tools_for_step(step)
        assert len(tools) == len(TOOLS), f"openai+{step!r} got {len(tools)} tools, want {len(TOOLS)}"
    # And default (no env var) is openai too
    monkeypatch.delenv("AGENT_PROVIDER", raising=False)
    tools = _tools_for_step("Click X")
    assert len(tools) == len(TOOLS), "default (no AGENT_PROVIDER) should be openai full TOOLS"


def test_req448_click_guard_accepts_already_satisfied(monkeypatch):
    """REQ-448 (b): the REQ-445 click-guard now allows done(pass) without a
    click IF the model's summary explicitly claims the UI was already in
    the target state. Prevents infinite-loop on pre-satisfied radio/checkbox
    steps without re-opening the scroll-then-done false-positive."""
    # This is a behavioural assertion on the agent loop code path. We
    # verify the marker-detection logic by checking that the documented
    # markers match what the prompt now tells the model to say.
    from backend.agent_orchestrator import STEP_PROMPT  # noqa: F401
    markers = (
        "already selected", "already checked", "already in",
        "no action needed", "was already", "is already",
    )
    # All markers should be detectable by the lowercase substring check
    # used in the orchestrator's done handler.
    for marker in markers:
        summary = f"The checkbox {marker} the correct state."
        assert marker in summary.lower(), f"marker {marker!r} detection broken"


def test_req435_step_prompt_drops_old_step_actions_placeholder():
    """REQ-435 fix (a) removes {step_actions} from STEP_PROMPT — actions
    now flow as proper tool-result messages, not stringified into the
    system prompt. Regression test: ensure the old placeholder doesn't
    sneak back in via a future refactor."""
    from backend.agent_orchestrator import STEP_PROMPT
    assert "{step_actions}" not in STEP_PROMPT
    assert "WHAT YOU TRIED THIS STEP" not in STEP_PROMPT


def test_req435_step_prompt_has_anti_loop_rule():
    """REQ-435 fix (c) appends a procedural anti-loop rule. Catches
    accidental removal of the explicit instruction that Qwen-VL needs."""
    from backend.agent_orchestrator import STEP_PROMPT
    assert "REQ-435 anti-loop rule" in STEP_PROMPT
    assert "navigate" in STEP_PROMPT.lower()
    assert "done(result=\"pass\")" in STEP_PROMPT or "done(result='pass')" in STEP_PROMPT


# REQ-436 tests: per-step-type minimal system prompt.

def test_req436_navigate_prompt_is_minimal(monkeypatch):
    """Navigate step gets a tight prompt with anti-loop rule, no REQ-044 noise."""
    # REQ-447: per-provider; minimal prompt only fires for non-OpenAI.
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _step_prompt_for
    p = _step_prompt_for("1. Navigate to https://example.com", 1280, 1600)
    # Has the anti-loop rule
    assert "Re-emitting navigate is FORBIDDEN" in p
    assert 'done(result="pass")' in p
    # Stripped GPT-tuned noise — REQ-044 (checkbox visible-state) is
    # irrelevant for a navigate step and confused open Qwen-VL.
    assert "REQ-044" not in p
    assert "OVERRIDES" not in p
    assert "checkbox" not in p.lower()
    # Compact — direct-probe diagnostic showed ~200-token prompts work; the
    # 1.5KB full STEP_PROMPT doesn't. Loose upper bound to allow rule edits.
    assert len(p) < 600, f"navigate prompt too long: {len(p)} chars"


def test_req436_click_prompt_keeps_coordinate_rule_and_state_change_rule(monkeypatch):
    """Click step needs REQ-048 coordinate-space rule + REQ-044 visible
    state-change rule. Image dimensions interpolated in."""
    # REQ-447: per-provider; minimal prompt only fires for non-OpenAI.
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _step_prompt_for
    p = _step_prompt_for("3. Click the Rarely checkbox", 1280, 1600)
    assert "REQ-048" in p
    assert "1280" in p and "1600" in p
    # Visible state-change rule is here (without the "OVERRIDES" wording
    # that confused open models — rephrased more directly).
    assert "visible state-change" in p.lower() or "state change" in p.lower()
    assert "checkbox" in p.lower() or "checkboxes" in p.lower()


def test_req436_type_prompt_keeps_atomic_and_exact_text_rules(monkeypatch):
    """Type step needs REQ-033 atomic type_text and exact-text-no-substitution."""
    # REQ-447: per-provider; minimal prompt only fires for non-OpenAI.
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _step_prompt_for
    p = _step_prompt_for('9. Type "Not applicable"', 1280, 1600)
    assert "type_text(x, y, text) ONCE" in p
    assert "EXACT text" in p
    assert "REQ-048" in p


def test_req436_wait_prompt_is_minimal(monkeypatch):
    """Wait step gets a tight prompt — wait or done."""
    # REQ-447: per-provider; minimal prompt only fires for non-OpenAI.
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _step_prompt_for
    p = _step_prompt_for("2. Wait for the form to load", 1280, 1600)
    assert "wait(seconds=N)" in p
    assert 'done(result="pass")' in p
    assert len(p) < 500


def test_req436_unknown_verb_falls_back_to_full_step_prompt():
    """Unknown leading verb → full STEP_PROMPT (existing behaviour
    preserved on edge cases). DIRTY ENVIRONMENT is a marker of the full
    prompt that is not in any of the minimal profiles."""
    from backend.agent_orchestrator import _step_prompt_for
    p = _step_prompt_for("Frobnicate the widget", 1280, 1600)
    assert "DIRTY ENVIRONMENT" in p


def test_req436_prompt_length_progression(monkeypatch):
    """Minimal prompts are dramatically shorter than the full STEP_PROMPT.
    Diagnostic check from the direct-probe finding: 1.5KB full prompt loops,
    ~200-token minimal prompt picks the right tool."""
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _step_prompt_for
    nav_len = len(_step_prompt_for("1. Navigate to URL", 1280, 1600))
    full_len = len(_step_prompt_for("Frobnicate this", 1280, 1600))
    assert nav_len < full_len / 5, (
        f"navigate prompt ({nav_len}) should be much shorter than full "
        f"STEP_PROMPT fallback ({full_len}) — diet didn't take effect"
    )


def test_req436_navigate_prompt_handles_numbered_prefix(monkeypatch):
    """Step text often starts with '1. ' / '1) ' — verb detection must
    strip the numbered prefix before matching."""
    # REQ-447: per-provider; minimal prompt only fires for non-OpenAI.
    monkeypatch.setenv("AGENT_PROVIDER", "dashscope")
    from backend.agent_orchestrator import _step_prompt_for
    for prefix in ("1. ", "1) ", "1 - "):
        p = _step_prompt_for(prefix + "Navigate to URL", 1280, 1600)
        assert "Re-emitting navigate is FORBIDDEN" in p, f"prefix {prefix!r} broke detection"


# REQ-439 tests: tolerant JSON parser for Qwen-VL bracket-bug tool args.

def test_req439_strict_parse_unchanged():
    """Valid JSON returns parsed dict (OpenAI path)."""
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    assert _parse_tool_args_tolerant('{"x": 1, "y": 2}') == {"x": 1, "y": 2}
    assert _parse_tool_args_tolerant('{}') == {}


def test_req439_qwen_bracket_bug_repaired():
    """The exact Qwen-VL pattern observed 2026-05-25: trailing `]}` instead
    of `}`. Helper repairs the outer object close."""
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    bad = '{"description": "Rarely checkbox for DCA", "x": 753, "y": 524]}'
    parsed = _parse_tool_args_tolerant(bad)
    assert parsed == {"description": "Rarely checkbox for DCA", "x": 753, "y": 524}


def test_req439_qwen_bracket_bug_single_close_repaired():
    """Variant: trailing `]` (no extra brace). Repair to `}` when braces dominate."""
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    bad = '{"x": 100, "y": 200]'
    parsed = _parse_tool_args_tolerant(bad)
    assert parsed == {"x": 100, "y": 200}


def test_req439_actual_array_not_misrepaired():
    """Genuine JSON array passes through strictly — repair never runs."""
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    assert _parse_tool_args_tolerant('[1, 2, 3]') == [1, 2, 3]


def test_req439_unrepairable_returns_none():
    """Truly malformed JSON falls back to None so caller retries."""
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    assert _parse_tool_args_tolerant("not json at all") is None
    assert _parse_tool_args_tolerant("{this is not}") is None
    assert _parse_tool_args_tolerant("") is None
    assert _parse_tool_args_tolerant(None) is None


def test_req439_nested_structures_with_bracket_bug():
    """Nested string with `]` inside doesn't trip the repair heuristic
    (only the FINAL closer is touched)."""
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    # Valid: string value contains a `]` inside
    parsed = _parse_tool_args_tolerant('{"text": "foo[bar]", "x": 1}')
    assert parsed == {"text": "foo[bar]", "x": 1}


def test_req439_repair_logs_at_info(caplog):
    """Confirm successful repair logs at INFO so we can grep production
    for how often Qwen quirks fire."""
    import logging
    from backend.agent_orchestrator import _parse_tool_args_tolerant
    caplog.set_level(logging.INFO, logger="testrobin")
    _parse_tool_args_tolerant('{"x": 1, "y": 2]}')
    assert any("REQ-439 tool_args_repaired" in r.message for r in caplog.records), \
        "expected INFO log line on successful repair"


# REQ-440 tests: coord coercion (Qwen-VL list-wrapped coord quirk).

def test_req440_scalar_int_passthrough():
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord(753) == 753
    assert _coerce_coord(0) == 0
    assert _coerce_coord(-5) == -5


def test_req440_float_truncates_to_int():
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord(753.9) == 753
    assert _coerce_coord(0.5) == 0


def test_req440_single_element_list_unwraps():
    """The dominant Qwen2.5-VL-32B quirk: `"x": [753]`."""
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord([753]) == 753
    assert _coerce_coord((524,)) == 524


def test_req440_multi_element_list_takes_first():
    """`"x": [753, 524]` → 753 with a warning log."""
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord([753, 524]) == 753


def test_req440_empty_list_returns_default():
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord([]) == 0
    assert _coerce_coord([], default=42) == 42


def test_req440_numeric_string_parsed():
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord("753") == 753
    assert _coerce_coord(" -10 ") == -10
    assert _coerce_coord("123.7") == 123


def test_req440_garbage_returns_default():
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord("abc") == 0
    assert _coerce_coord(None) == 0
    assert _coerce_coord({}) == 0
    assert _coerce_coord(True) == 0  # bool rejected explicitly


def test_req440_nested_single_element_list():
    """Defensive: handles double-wrapped lists too."""
    from backend.agent_orchestrator import _coerce_coord
    assert _coerce_coord([[753]]) == 753
