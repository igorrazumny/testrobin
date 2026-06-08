"""Tests for agent_orchestrator — REQ-032 per-step action history, REQ-033 type_text combines click+type, REQ-034 merge click+type pairs."""

import asyncio

import pytest

from backend.agent_orchestrator import (
    AGENT_SYSTEM, TOOLS, _execute_tool,
    _is_click_on_input, _is_type_step,
    _png_dimensions, _to_css, _overlay_target_dot,
    merge_click_type_pairs,
)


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


# --- Behavioral tests for _execute_tool ---------------------------------


class _SendRecorder:
    """Captures messages passed to the (async) ws_send callable."""
    def __init__(self):
        self.messages = []

    async def __call__(self, msg):
        self.messages.append(msg)


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch):
    """Keep tests fast: several paths call asyncio.sleep — POINTER_DWELL_S (REQ-562),
    POST_SCROLL_SETTLE_S (REQ-566), and _execute_tool's click/navigate waits. No test
    needs to actually wait. The REQ-566 tests re-patch asyncio.sleep in their own body to
    RECORD durations, which overrides this no-op for the duration of that test."""
    real_sleep = asyncio.sleep  # captured BEFORE patch to avoid recursion
    async def _instant(_s):
        await real_sleep(0)  # yield to the event loop without the wall-clock wait
    monkeypatch.setattr(asyncio, "sleep", _instant)


@pytest.fixture
def mock_wait(monkeypatch):
    """Patch _wait_for_message so _execute_tool returns synchronously."""
    async def fake(_msg_type, _step, _queue, timeout=10, run=None):  # noqa: ARG001
        # REQ-562 fix: _wait_for_message returns the UNWRAPPED data dict (orchestrator
        # does msg.get("data")), so the mock must too — matching production.
        return {"status": "done"}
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
        "confirmation_unverified",  # REQ-052 — pre-click confirmation loop exhausted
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


# REQ-559: REQ-037 get_focused_element tests removed — the DOM-query tool was
# deleted (vision-only, REQ-528; the extension no longer answers it).


def test_req559_get_focused_element_tool_removed():
    """REQ-559: the DOM get_focused_element tool must be gone (vision-only)."""
    import backend.agent_orchestrator as ao
    names = {t["function"]["name"] for t in ao.TOOLS}
    assert "get_focused_element" not in names
    assert names == {"click", "type_text", "navigate", "scroll", "wait", "done", "stuck"}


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
    assert len(sends.messages) == 1
    msg = sends.messages[0]
    assert msg["type"] == "click_at"
    # Image-space (1580, 1080) → CSS-space (790, 540)
    assert msg["x"] == 790
    assert msg["y"] == 540


def test_req048_click_passes_through_when_dims_omitted(mock_wait):
    """REQ-048 backwards-compat: legacy callers / tests that don't pass
    image/viewport dims get identity behavior (no translation)."""
    sends = _SendRecorder()
    asyncio.run(_execute_tool(
        "click", {"x": 100, "y": 200, "description": "x"},
        sends, asyncio.Queue(), object(), 1,
    ))
    assert sends.messages[0]["x"] == 100
    assert sends.messages[0]["y"] == 200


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

    run = ExecutionRun(run_id="t1", session_id="s1", steps=[{"step_number": 1}])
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

    run = ExecutionRun(run_id="t2", session_id="s2", steps=[{"step_number": 1}])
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


def _make_b64_png(w, h):
    """Build a base64-encoded minimal PNG of given dims for use in test mocks."""
    import base64 as b64
    return b64.b64encode(_make_png_bytes(w, h)).decode("ascii")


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


# ────────────────────────────────────────────────────────────────────────
# REQ-561 — accumulating tool-calling conversation (visual memory)
# ────────────────────────────────────────────────────────────────────────

def test_req561_agent_system_has_scroll_physics_and_current_view_authority():
    """REQ-561 #4/#5: the system prompt must state scroll physics and current-view
    authority so the model reuses an earlier column's X on a later row."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    s = AGENT_SYSTEM.lower()
    assert "vertical scroll preserves x" in s
    assert "horizontal scroll preserves y" in s
    assert "latest screenshot" in s  # current-view authority
    assert "memory" in s             # older screenshots are memory
    # REQ-044 state-change rule survives in the new prompt.
    assert all(w in s for w in ("checkbox", "radio", "toggle", "star"))
    assert "state change" in s


def test_req561_agent_system_formats_with_step_and_history_only():
    """REQ-561: AGENT_SYSTEM takes step_text + history (no per-call image dims —
    those now ride on each screenshot's label)."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    rendered = AGENT_SYSTEM.format(step_text="Click Rarely for BCSQLS", history="none")
    assert "Click Rarely for BCSQLS" in rendered


def test_req561_screenshot_label_carries_id_size_and_scroll_offset():
    """REQ-561 #1/#2: each screenshot is labeled with id, viewport size, scroll_offset."""
    from backend.agent_orchestrator import _screenshot_label
    cap = {"image_width": 1280, "image_height": 800, "scroll_x": 0, "scroll_y": 640}
    label = _screenshot_label(3, cap, "after scroll down")
    assert "screenshot_id=3" in label
    assert "1280x800" in label
    assert "scroll_offset=(x=0, y=640)" in label
    assert "after scroll down" in label


def test_req561_image_user_msg_has_text_label_then_image_block():
    """REQ-561: the per-screenshot user turn carries a text label + an image block,
    so the screenshot persists in the conversation as visual memory."""
    from backend.agent_orchestrator import _image_user_msg
    cap = {"image_width": 1000, "image_height": 900, "scroll_x": 0, "scroll_y": 0,
           "b64": "AAAA"}
    msg = _image_user_msg(1, cap, "initial view")
    assert msg["role"] == "user"
    kinds = [c["type"] for c in msg["content"]]
    assert kinds == ["text", "image_url"]
    assert msg["content"][1]["image_url"]["url"].startswith("data:image/png;base64,AAAA")
    assert msg["content"][1]["image_url"]["detail"] == "high"


def test_req561_loop_appends_assistant_and_tool_turns_not_fresh_rebuild():
    """REQ-561 #1: the agent loop must build a PERSISTENT conversation — append the
    assistant turn and a tool/user turn per iteration — not rebuild a single-turn
    prompt. Asserted via source inspection of agent_execute_run."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao.agent_execute_run)
    assert "messages.append(assistant_msg)" in src, "must append a normalized assistant turn"
    assert '"role": "tool"' in src, "must append a tool-result turn"
    assert "_image_user_msg(" in src, "must append the resulting screenshot as an image turn"
    # The confirm loop must be gone.
    assert "_confirm_click_position" not in src


def test_req561_no_confirm_loop_in_module():
    """REQ-561 Option A: the pre-click confirm loop is removed from the module."""
    import backend.agent_orchestrator as ao
    assert not hasattr(ao, "_confirm_click_position")
    assert not hasattr(ao, "MAX_CONFIRMATION_ROUNDS")


def test_req561_loop_accumulates_conversation_with_images_behavioral(monkeypatch):
    """REQ-561 (behavioral): running the agent loop builds a GROWING
    multi-turn conversation — the 2nd model call sees BOTH screenshots, a NORMALIZED
    assistant tool_call turn, and a tool-result turn keyed by the tool_call id."""
    import copy
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    captured = []
    caps = [
        {"b64": "IMG1", "image_width": 1000, "image_height": 900,
         "viewport_width": 1000, "viewport_height": 900, "scroll_x": 0, "scroll_y": 0},
        {"b64": "IMG2", "image_width": 1000, "image_height": 900,
         "viewport_width": 1000, "viewport_height": 900, "scroll_x": 0, "scroll_y": 500},
        {"b64": "IMG3", "image_width": 1000, "image_height": 900,
         "viewport_width": 1000, "viewport_height": 900, "scroll_x": 0, "scroll_y": 500},
    ]
    cap_iter = iter(caps)

    async def fake_capture(*a, **k):
        return next(cap_iter, caps[-1])

    async def fake_exec(*a, **k):
        return "done"

    responses = [
        {"choices": [{"message": {"content": "scrolling", "tool_calls": [
            {"id": "c1", "function": {"name": "scroll", "arguments": '{"direction": "down"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "c2", "function": {"name": "done", "arguments": '{"result": "pass", "summary": "ok"}'}}]}}]},
    ]
    resp_iter = iter(responses)

    def fake_call(role, messages, **k):
        captured.append(copy.deepcopy(messages))
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = next(resp_iter)
        return r

    monkeypatch.setattr(ao, "_capture_screenshot", fake_capture)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)

    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": "Press the X button"}])

    async def ws_send(_msg):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))

    assert len(captured) == 2, "loop should make 2 model calls (scroll, then done)"
    second = captured[1]
    imgs = [c for m in second if isinstance(m.get("content"), list)
            for c in m["content"] if c.get("type") == "image_url"]
    assert len(imgs) == 2, "2nd call must see BOTH screenshots (visual memory across turns)"
    asst = [m for m in second if m.get("role") == "assistant"]
    assert asst and asst[0].get("tool_calls"), "assistant tool_call turn must accumulate"
    assert set(asst[0].keys()) <= {"role", "content", "tool_calls"}, "assistant msg must be normalized"
    tools = [m for m in second if m.get("role") == "tool"]
    assert tools and tools[0].get("tool_call_id") == "c1", "tool-result turn keyed by tool_call id"


def _drive_loop_recording_sleeps(monkeypatch, tool_calls, exec_results, step_desc):
    """Run agent_execute_run over a fixed (tool_name, json_args) sequence with all I/O
    mocked, and return the list of asyncio.sleep durations the loop incurred. Shared by the
    REQ-566 settle tests. exec_results maps tool_name -> _execute_tool return (default 'done').
    rec_sleep keeps the event-loop yield (await real sleep(0)) so async scheduling is honest."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    sleeps = []
    real_sleep = asyncio.sleep  # captured before patch (avoids recursion)

    async def rec_sleep(s):
        sleeps.append(s)
        await real_sleep(0)  # preserve the event-loop yield point

    cap = {"b64": "IMG", "image_width": 1000, "image_height": 900,
           "viewport_width": 1000, "viewport_height": 900, "scroll_x": 0, "scroll_y": 0}

    async def fake_capture(*a, **k):
        return dict(cap)

    async def fake_exec(name, *a, **k):
        return exec_results.get(name, "done")

    async def fake_wait(*a, **k):  # marker_result etc.
        return {"status": "done"}

    resp_iter = iter([
        {"choices": [{"message": {"content": name, "tool_calls": [
            {"id": f"c{i}", "function": {"name": name, "arguments": args}}]}}]}
        for i, (name, args) in enumerate(tool_calls)
    ])

    def fake_call(role, messages, **k):
        r = MagicMock()
        r.status_code = 200
        r.json.return_value = next(resp_iter)
        return r

    monkeypatch.setattr(ao.asyncio, "sleep", rec_sleep)
    monkeypatch.setattr(ao, "_capture_screenshot", fake_capture)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)

    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": step_desc}])

    async def ws_send(_msg):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    return sleeps


_DONE_CALL = ("done", '{"result": "pass", "summary": "ok"}')


def test_req566_successful_scroll_waits_post_scroll_settle(monkeypatch):
    """REQ-566 (TC-REQ-566-01): a SUCCESSFUL scroll sleeps POST_SCROLL_SETTLE_S exactly
    once, BEFORE the frame the model acts on is captured (layout-settle)."""
    import backend.agent_orchestrator as ao
    monkeypatch.setattr(ao, "POST_SCROLL_SETTLE_S", 1.0)
    sleeps = _drive_loop_recording_sleeps(
        monkeypatch, [("scroll", '{"direction": "down"}'), _DONE_CALL],
        {"scroll": "scrolled"}, "Scroll then finish")
    assert sleeps.count(1.0) == 1, f"expected one post-scroll settle of 1.0s, got {sleeps}"


def test_req566_failed_scroll_skips_settle(monkeypatch):
    """REQ-566 (TC-REQ-566-02): a timed-out / failed scroll must NOT incur the settle."""
    import backend.agent_orchestrator as ao
    monkeypatch.setattr(ao, "POST_SCROLL_SETTLE_S", 1.0)
    sleeps = _drive_loop_recording_sleeps(
        monkeypatch, [("scroll", '{"direction": "down"}'), _DONE_CALL],
        {"scroll": "timeout"}, "Scroll then finish")
    assert 1.0 not in sleeps, f"failed scroll must skip the settle, got {sleeps}"


def test_req566_non_scroll_tool_skips_settle(monkeypatch):
    """REQ-566 (TC-REQ-566-03): a non-scroll continuation tool (click) REACHES the
    post-action capture path but must NOT incur the settle — only scroll does. (done() can't
    prove this: it exits the loop before the capture/settle; click flows through it.)"""
    import backend.agent_orchestrator as ao
    monkeypatch.setattr(ao, "POST_SCROLL_SETTLE_S", 1.0)
    monkeypatch.setattr(ao, "POINTER_DWELL_S", 0.0)  # no pointer-dwell sleep to disambiguate
    sleeps = _drive_loop_recording_sleeps(
        monkeypatch,
        [("click", '{"x": 100, "y": 100, "description": "the X button"}'), _DONE_CALL],
        {"click": "done"}, "Press the X button")  # non-input step → no REQ-035 early break
    assert 1.0 not in sleeps, f"non-scroll click must not incur the post-scroll settle, got {sleeps}"


def test_req561_navigate_resets_visual_context(monkeypatch):
    """REQ-561 #7: after a successful navigate the conversation is rebuilt to
    system + the new page screenshot (no stale prior-page frames)."""
    import copy
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    captured = []
    cap_iter = iter([
        {"b64": f"IMG{i}", "image_width": 800, "image_height": 600,
         "viewport_width": 800, "viewport_height": 600, "scroll_x": 0, "scroll_y": 0}
        for i in range(1, 6)
    ])

    async def fake_capture(*a, **k):
        return next(cap_iter)

    async def fake_exec(*a, **k):
        return "done"

    responses = [
        {"choices": [{"message": {"content": "go", "tool_calls": [
            {"id": "n1", "function": {"name": "navigate", "arguments": '{"url": "https://x"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "d1", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)

    def fake_call(role, messages, **k):
        captured.append(copy.deepcopy(messages))
        r = MagicMock(); r.status_code = 200; r.json.return_value = next(resp_iter)
        return r

    monkeypatch.setattr(ao, "_capture_screenshot", fake_capture)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": "Go to site"}])

    async def ws_send(_msg):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    # 2nd call (after navigate) must have exactly ONE screenshot — the new page,
    # not the pre-navigate frame.
    second = captured[1]
    imgs = [c for m in second if isinstance(m.get("content"), list)
            for c in m["content"] if c.get("type") == "image_url"]
    assert len(imgs) == 1, "navigate must reset visual context to the new page only"


def test_req561_loop_fails_loud_on_max_iters(monkeypatch):
    """REQ-561 #6/#8: when the model never finishes, the step fails loud
    with max_attempts after MAX_STEP_ITERS — no silent truncation, no hang."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun, RunStatus

    monkeypatch.setattr(ao, "MAX_STEP_ITERS", 2)
    cap = {"b64": "IMG", "image_width": 800, "image_height": 600,
           "viewport_width": 800, "viewport_height": 600, "scroll_x": 0, "scroll_y": 0}

    async def fake_capture(*a, **k):
        return dict(cap)

    async def fake_exec(*a, **k):
        return "done"

    def fake_call(role, messages, **k):
        r = MagicMock(); r.status_code = 200
        r.json.return_value = {"choices": [{"message": {"content": "scroll", "tool_calls": [
            {"id": "s", "function": {"name": "scroll", "arguments": '{"direction": "down"}'}}]}}]}
        return r

    monkeypatch.setattr(ao, "_capture_screenshot", fake_capture)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": "do thing"}])

    async def ws_send(_m):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    assert run.status == RunStatus.ABORTED
    assert "max attempts" in (run.status_message or "").lower()


def test_req561_loop_routes_through_platform_not_openai():
    """REQ-561 #9: the agent loop routes inference via inference_provider.call_chat,
    never a direct provider URL."""
    import inspect, backend.agent_orchestrator as ao
    src = inspect.getsource(ao.agent_execute_run)
    assert "_provider_call_chat(" in src
    assert "api.openai.com" not in inspect.getsource(ao)


def test_req561_multiple_tool_calls_sliced_to_first(monkeypatch):
    """REQ-561: if the model emits multiple tool_calls, the appended
    assistant turn carries ONLY the first, matched by exactly one tool result — so the
    next request is schema-valid (no orphan tool_calls -> 400)."""
    import copy
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    captured = []
    cap = {"b64": "IMG", "image_width": 800, "image_height": 600,
           "viewport_width": 800, "viewport_height": 600, "scroll_x": 0, "scroll_y": 0}

    async def fake_capture(*a, **k):
        return dict(cap)

    async def fake_exec(*a, **k):
        return "done"

    responses = [
        {"choices": [{"message": {"content": "multi", "tool_calls": [
            {"id": "a", "function": {"name": "scroll", "arguments": '{"direction": "down"}'}},
            {"id": "b", "function": {"name": "click", "arguments": '{"x": 1, "y": 2, "description": "x"}'}},
        ]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "d", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)

    def fake_call(role, messages, **k):
        captured.append(copy.deepcopy(messages))
        r = MagicMock(); r.status_code = 200; r.json.return_value = next(resp_iter)
        return r

    monkeypatch.setattr(ao, "_capture_screenshot", fake_capture)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "do"}])

    async def ws_send(_m):
        return None

    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    second = captured[1]
    asst = [m for m in second if m.get("role") == "assistant"][0]
    assert len(asst["tool_calls"]) == 1, "assistant turn must carry only the executed tool call"
    tool_msgs = [m for m in second if m.get("role") == "tool"]
    assert len(tool_msgs) == 1, "exactly one tool result (schema-valid)"
    assert tool_msgs[0]["tool_call_id"] == "a"


def test_req562_click_shows_pointer_before_click_clean_ai_frame(monkeypatch):
    """REQ-562 (reworked): a click shows a USER pointer (show_marker) at the click point,
    but the AI's post-action capture stays CLEAN (no keep_marker)."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    monkeypatch.setattr(ao, "POINTER_DWELL_S", 0.0)  # keep the test fast
    sent = []
    png_b64 = _make_b64_png(800, 600)

    async def ws_send(m):
        sent.append(m)

    async def fake_wait(msg_type, step, queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "marker_result":
            return {"ok": True}
        if msg_type == "screenshot_result":
            return {"screenshot": png_b64, "viewport": {"width": 800, "height": 600}}
        return None

    async def fake_exec(name, args, *a, **k):
        sent.append({"type": "__execute__", "tool": name})  # record order vs show_marker
        return "done"

    responses = [
        {"choices": [{"message": {"content": "click", "tool_calls": [
            {"id": "c1", "function": {"name": "click", "arguments": '{"x": 400, "y": 300, "description": "X"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "c2", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)

    def fake_call(role, messages, **k):
        r = MagicMock(); r.status_code = 200; r.json.return_value = next(resp_iter)
        return r

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s",
                       steps=[{"step_number": 1, "description": "Press the X button"}])
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))

    markers = [m for m in sent if m.get("type") == "show_marker"]
    assert markers, "a click must show a user pointer (show_marker) at the click point"
    assert markers[0]["x"] == 400 and markers[0]["y"] == 300, "pointer at the translated CSS point"
    keep = [m for m in sent if m.get("type") == "take_screenshot" and m.get("keep_marker")]
    assert keep == [], "the AI capture must stay clean (no keep_marker)"
    # pointer must be shown BEFORE the click executes
    types = [m.get("type") for m in sent]
    assert types.index("show_marker") < types.index("__execute__"), "pointer must precede the click"


def test_req562_scroll_does_not_show_marker(monkeypatch):
    """REQ-562: a non-positional action (scroll) must NOT trigger show_marker."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    sent = []
    png_b64 = _make_b64_png(800, 600)

    async def ws_send(m):
        sent.append(m)

    async def fake_wait(msg_type, step, queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "screenshot_result":
            return {"screenshot": png_b64, "viewport": {"width": 800, "height": 600}}
        return None

    async def fake_exec(*a, **k):
        return "done"

    responses = [
        {"choices": [{"message": {"content": "scroll", "tool_calls": [
            {"id": "s", "function": {"name": "scroll", "arguments": '{"direction": "down"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "d", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_execute_tool", lambda *a, **k: fake_exec())
    def fake_call(role, messages, **k):
        r = MagicMock(); r.status_code = 200; r.json.return_value = next(resp_iter); return r
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "scroll down"}])
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    assert [m for m in sent if m.get("type") == "show_marker"] == [], "scroll must not show a marker"


def test_req562_marker_timeout_no_keep_marker_capture(monkeypatch):
    """REQ-562: if show_marker times out, do NOT claim the marker — the
    post-action capture must NOT set keep_marker (no lying about a ring)."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    sent = []
    png_b64 = _make_b64_png(800, 600)

    async def ws_send(m):
        sent.append(m)

    async def fake_wait(msg_type, step, queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "screenshot_result":
            return {"screenshot": png_b64, "viewport": {"width": 800, "height": 600}}
        if msg_type == "marker_result":
            return None  # timeout
        return None

    async def fake_exec(*a, **k):
        return "done"

    responses = [
        {"choices": [{"message": {"content": "click", "tool_calls": [
            {"id": "c1", "function": {"name": "click", "arguments": '{"x": 100, "y": 100, "description": "X"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "c2", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_execute_tool", lambda *a, **k: fake_exec())
    def fake_call(role, messages, **k):
        r = MagicMock(); r.status_code = 200; r.json.return_value = next(resp_iter); return r
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "Press the X button"}])
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    keep = [m for m in sent if m.get("type") == "take_screenshot" and m.get("keep_marker")]
    assert keep == [], "marker timeout must not produce a keep_marker capture"


@pytest.mark.parametrize("name,args", [
    ("click", {"x": 100, "y": 100, "description": "x"}),
    ("type_text", {"x": 100, "y": 100, "text": "hi"}),
    ("navigate", {"url": "https://example.com"}),
])
def test_req562_execute_tool_returns_status_not_unknown(mock_wait, name, args):
    """REQ-562 fix: _execute_tool must read status directly (no double .get), so a
    successful action returns 'done' — not 'unknown'. The 'unknown' bug (inherited from
    the 5e6f8f0 restore) made the marker gate + REQ-035 optimistic focus dead. Guard all
    three fixed call sites (click / type_text / navigate)."""
    result = asyncio.run(_execute_tool(
        name, args, _SendRecorder(), asyncio.Queue(), object(), 1,
        image_width=1000, image_height=1000, viewport_width=1000, viewport_height=1000,
    ))
    assert result == "done", f"{name} must return 'done', got {result!r}"


# ────────────────────────────────────────────────────────────────────────
# REQ-560 — downscale model-facing screenshots
# ────────────────────────────────────────────────────────────────────────

def _pil_png(w, h):
    import pytest as _pt
    _pt.importorskip("PIL")  # REQ-560: skip (don't crash) in PIL-less envs
    from io import BytesIO
    from PIL import Image
    b = BytesIO(); Image.new("RGB", (w, h), (120, 180, 60)).save(b, format="PNG")
    return b.getvalue()


def test_req560_downscale_shrinks_long_edge_to_cap():
    from backend.agent_orchestrator import _downscale_for_model
    out, w, h = _downscale_for_model(_pil_png(2056, 2226), max_edge=1280)
    assert max(w, h) == 1280, f"long edge must be capped at 1280, got {w}x{h}"
    assert (w, h) == (1182, 1280), f"aspect preserved, got {w}x{h}"


def test_req560_downscale_never_upscales():
    from backend.agent_orchestrator import _downscale_for_model
    src = _pil_png(800, 600)
    out, w, h = _downscale_for_model(src, max_edge=1280)
    assert (w, h) == (800, 600) and out is src, "image within cap must be unchanged (no upscale)"


def test_req560_downscale_disabled_passthrough():
    from backend.agent_orchestrator import _downscale_for_model
    src = _pil_png(2000, 1500)
    out, w, h = _downscale_for_model(src, max_edge=0)
    assert (w, h) == (2000, 1500) and out is src, "max_edge=0 disables downscaling"


def test_req560_to_css_consistent_between_full_and_downscaled():
    """REQ-560 #4: a click maps to the SAME CSS point whether grounded at full-res
    or downscaled. Uses the REAL dims _downscale_for_model produces (not hardcoded),
    so it actually exercises the downscale->coordinate pipeline."""
    from backend.agent_orchestrator import _to_css, _downscale_for_model
    vw, vh = 1028, 1113            # real CSS viewport
    full_w, full_h = 2056, 2226    # native (DPR ~2)
    _, ds_w, ds_h = _downscale_for_model(_pil_png(full_w, full_h), max_edge=1280)
    assert (ds_w, ds_h) != (full_w, full_h), "precondition: image was actually downscaled"
    # same physical point at ~60% across / 50% down, expressed in each image's space
    css_from_full = _to_css(round(0.6 * full_w), round(0.5 * full_h), full_w, full_h, vw, vh)
    css_from_ds = _to_css(round(0.6 * ds_w), round(0.5 * ds_h), ds_w, ds_h, vw, vh)
    assert abs(css_from_full[0] - css_from_ds[0]) <= 2
    assert abs(css_from_full[1] - css_from_ds[1]) <= 2


def test_req560_downscale_graceful_on_pil_failure(monkeypatch):
    """REQ-560 #5: if PIL resize fails, return the ORIGINAL bytes + true dims (no crash)."""
    import pytest as _pt
    _pt.importorskip("PIL")
    import backend.agent_orchestrator as ao
    src = _pil_png(2000, 1500)
    import PIL.Image
    def boom(*a, **k):
        raise RuntimeError("simulated PIL failure")
    monkeypatch.setattr(PIL.Image, "open", boom)
    out, w, h = ao._downscale_for_model(src, max_edge=1280)
    assert out is src, "must return the original bytes on PIL failure"
    assert (w, h) == (2000, 1500), "must report true dims (no downscale) on failure"


def test_req560_capture_screenshot_downscales_and_keeps_viewport(monkeypatch):
    """REQ-560 #3/#4 (integration): _capture_screenshot downscales the b64 + dims to the
    cap while leaving viewport dims as the real CSS values; b64 matches the downscaled dims."""
    import pytest as _pt
    _pt.importorskip("PIL")
    import base64
    import backend.agent_orchestrator as ao
    b64 = base64.b64encode(_pil_png(2056, 2226)).decode("ascii")

    async def fake_wait(msg_type, step, queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "screenshot_result":
            return {"screenshot": b64, "viewport": {"width": 1028, "height": 1113}}
        return None

    async def fake_send(_m):
        return None

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    cap = asyncio.run(ao._capture_screenshot(fake_send, asyncio.Queue(), object(), 1))
    assert max(cap["image_width"], cap["image_height"]) == 1280, "must downscale to the cap"
    assert (cap["viewport_width"], cap["viewport_height"]) == (1028, 1113), "viewport stays real CSS"
    dw, dh = ao._png_dimensions(base64.b64decode(cap["b64"]))
    assert (dw, dh) == (cap["image_width"], cap["image_height"]), "b64 matches the reported dims"


def test_req562_pointer_failure_still_clicks(monkeypatch):
    """REQ-562: if the pre-click pointer fails (marker_result raises), the click
    must still execute (cosmetic failure does not orphan the run)."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    monkeypatch.setattr(ao, "POINTER_DWELL_S", 0.0)
    sent = []
    png_b64 = _make_b64_png(800, 600)

    async def ws_send(m):
        sent.append(m)

    async def fake_wait(msg_type, step, queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "marker_result":
            raise RuntimeError("simulated marker failure")
        if msg_type == "screenshot_result":
            return {"screenshot": png_b64, "viewport": {"width": 800, "height": 600}}
        return None

    async def fake_exec(name, args, *a, **k):
        sent.append({"type": "__execute__", "tool": name})
        return "done"

    responses = [
        {"choices": [{"message": {"content": "click", "tool_calls": [
            {"id": "c1", "function": {"name": "click", "arguments": '{"x": 100, "y": 100, "description": "X"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "c2", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)
    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat",
                        lambda role, m, **k: (lambda r: (setattr(r, "status_code", 200),
                                                         setattr(r, "json", lambda: next(resp_iter)), r)[-1])(MagicMock()))
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "Press X button"}])
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    assert any(m.get("type") == "__execute__" for m in sent), "click must run despite pointer failure"


def test_req562_dwell_invoked_when_positive(monkeypatch):
    """REQ-562: with POINTER_DWELL_S > 0, the dwell sleep is actually invoked for a click."""
    from unittest.mock import MagicMock
    import backend.agent_orchestrator as ao
    from backend.orchestrator import ExecutionRun

    monkeypatch.setattr(ao, "POINTER_DWELL_S", 0.3)
    slept = []
    png_b64 = _make_b64_png(800, 600)

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(ao.asyncio, "sleep", fake_sleep)

    async def ws_send(_m):
        return None

    async def fake_wait(msg_type, step, queue, timeout=None, run=None):  # noqa: ARG001
        if msg_type == "marker_result":
            return {"ok": True}
        if msg_type == "screenshot_result":
            return {"screenshot": png_b64, "viewport": {"width": 800, "height": 600}}
        return None

    async def fake_exec(name, args, *a, **k):
        return "done"

    responses = [
        {"choices": [{"message": {"content": "click", "tool_calls": [
            {"id": "c1", "function": {"name": "click", "arguments": '{"x": 100, "y": 100, "description": "X"}'}}]}}]},
        {"choices": [{"message": {"content": "done", "tool_calls": [
            {"id": "c2", "function": {"name": "done", "arguments": '{"result": "pass"}'}}]}}]},
    ]
    resp_iter = iter(responses)

    def fake_call(role, m, **k):
        r = MagicMock(); r.status_code = 200; r.json.return_value = next(resp_iter); return r

    monkeypatch.setattr(ao, "_wait_for_message", fake_wait)
    monkeypatch.setattr(ao, "_execute_tool", fake_exec)
    monkeypatch.setattr(ao, "_provider_call_chat", fake_call)
    run = ExecutionRun(run_id="t", session_id="s", steps=[{"step_number": 1, "description": "Press X button"}])
    asyncio.run(ao.agent_execute_run(run, ws_send, asyncio.Queue(), None))
    assert 0.3 in slept, f"dwell of 0.3s must be invoked; got {slept}"


def test_req569_prompt_requires_visible_set_state_and_no_false_pass():
    """REQ-569: a select-control (checkbox/radio/star) step must verify the control is
    VISIBLY set before pass, re-aim HIGHER on a miss, and NEVER pass on exhaustion/thrash."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    s = AGENT_SYSTEM.lower()
    assert "req-569" in s, "prompt must carry the select-control verification/recover rule"
    # re-aim recovery, biased HIGHER (the constant under-shoot)
    assert "higher" in s and "re-aim" in s
    # contiguous phrases tied to the false-pass rule (not loose independent words, which
    # would survive an accidental deletion of the REQ-569 clause)
    assert "running low on attempts" in s
    assert 'never call done(result="pass") for a select-control step unless the set state' in s


def test_req568_scroll_uses_overlap_fraction_and_smooth():
    """REQ-568: content.js scrolls 0.75 of the viewport (overlap, not a full screen) and
    animates smoothly. The repo has no JS unit harness, so assert the math/behavior at the
    source level (node --check covers syntax; this covers the 0.75 contract + smooth)."""
    from pathlib import Path
    js = (Path(__file__).resolve().parents[2] / "extension" / "content.js").read_text()
    assert "TR_SCROLL_FRACTION = 0.75" in js
    # the delta is round(viewport * fraction), NOT the full viewport (the top-edge-dump bug)
    assert "Math.round(vh * TR_SCROLL_FRACTION)" in js
    assert "Math.round(vw * TR_SCROLL_FRACTION)" in js
    # smooth, followable animation on BOTH the window and container scroll
    assert 'TR_SCROLL_BEHAVIOR = "smooth"' in js
    assert js.count("behavior: TR_SCROLL_BEHAVIOR") >= 2
    # settle ceiling raised so the capture waits for the smooth animation to land
    assert "TR_SCROLL_SETTLE_MAX_MS = 2000" in js


def test_req563_prompt_requires_typed_text_visible_before_pass():
    """REQ-563: the system prompt must require a type step to verify the typed text is
    visibly present in the field before pass (no blind type-pass)."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    s = AGENT_SYSTEM.lower()
    assert "req-563" in s or "typed-text check" in s, "prompt must carry the type-verification rule"
    assert "type_text" in s
    assert "visibly present" in s or "visible" in s
    # must tell the model an empty/unchanged field means the type missed → retry/fail, not pass
    assert "empty" in s and ("missed" in s)
    assert "never report a type as passed" in s
    # REQ-563: must require re-aimed retries before failing (recover from mislocation)
    assert "re-aim" in s and ("2-3" in s or "2–3" in s or "at least 2" in s)


def test_req563_max_step_iters_default_18(monkeypatch):
    """REQ-563: per-step budget default is 18 (bumped from 12) so re-aim retries aren't
    starved. Strictly validate the code default regardless of CI env state."""
    monkeypatch.delenv("AGENT_MAX_STEP_ITERS", raising=False)
    import importlib, backend.agent_orchestrator as ao
    importlib.reload(ao)
    try:
        assert ao.MAX_STEP_ITERS == 18
    finally:
        importlib.reload(ao)  # restore module for the rest of the suite


def test_req566_post_scroll_settle_env_parsing(monkeypatch):
    """REQ-566 TC-REQ-566-04: AGENT_POST_SCROLL_SETTLE_S defaults to 1.0, is configurable,
    0 disables (loop guards on >0), and invalid values fall back to 1.0 (ValueError-guarded)."""
    import importlib, backend.agent_orchestrator as ao
    try:
        for env, expected in [(None, 1.0), ("0.5", 0.5), ("0", 0.0), ("abc", 1.0)]:
            monkeypatch.delenv("AGENT_POST_SCROLL_SETTLE_S", raising=False)
            if env is not None:
                monkeypatch.setenv("AGENT_POST_SCROLL_SETTLE_S", env)
            importlib.reload(ao)
            assert ao.POST_SCROLL_SETTLE_S == expected, f"env={env!r}"
    finally:
        monkeypatch.delenv("AGENT_POST_SCROLL_SETTLE_S", raising=False)
        importlib.reload(ao)  # restore module for the rest of the suite


def test_req563_prompt_has_scroll_discipline():
    """REQ-563: prompt must discourage back-and-forth scroll thrashing."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    s = AGENT_SYSTEM.lower()
    assert "scroll discipline" in s
    assert "back and forth" in s or "up/down/up/down" in s
    # must NOT forbid purposeful scroll-up-to-read-header (REQ-561) — only aimless oscillation
    assert "purpose" in s


def test_req563_prompt_has_anchoring_heuristic():
    """REQ-563: prompt must teach anchoring — locate a target relative to a known
    landmark, and if the 'after' element (Y) is visible you scrolled too far → re-anchor."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    s = AGENT_SYSTEM.lower()
    assert "anchor" in s
    assert "landmark" in s or "relative to" in s
    assert "scrolled too far" in s or "too far" in s


def test_req565_prompt_requires_outcome_verification_with_scroll():
    """REQ-565: prompt must require verifying the step's Expected OUTCOME (not just the
    dispatched action), scrolling the scrollable area for outcomes that span >1 view, and
    clear/reset only passing once the form is verified empty (not 'dialog gone')."""
    from backend.agent_orchestrator import AGENT_SYSTEM
    s = AGENT_SYSTEM.lower()
    assert "verify the outcome" in s or "expected outcome" in s
    assert "dispatched" in s  # not just because the action was dispatched
    assert "scroll" in s and "scrollable" in s
    # clear/reset must verify empty form, not closed dialog
    assert ("cleared" in s or "reset to empty" in s)
    assert "closed dialog is not proof" in s or "a closed dialog is not proof" in s
