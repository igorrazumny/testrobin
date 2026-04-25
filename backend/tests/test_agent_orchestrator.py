"""Tests for agent_orchestrator — REQ-032 per-step action history."""

from backend.agent_orchestrator import STEP_PROMPT, _format_step_actions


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
