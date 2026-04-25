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
