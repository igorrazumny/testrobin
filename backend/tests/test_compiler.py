"""Tests for step compiler (LLM-based via ColdVault API)."""

import json
from unittest.mock import patch, MagicMock

import pytest

from backend.compiler import compile_steps, _validate_compiled_step


def _step(desc, expected="", data=None, num=1):
    return {"step_number": num, "description": desc, "expected_result": expected, "test_data": data}


def _mock_llm_response(steps):
    """Build a mock requests.Response matching OpenAI API shape."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(steps)}}],
        "model": "gpt-4.1-mini",
        "usage": {"total_tokens": 100},
    }
    return mock_resp


@patch("backend.compiler.OPENAI_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_single_step(mock_post):
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Click the Save button", "action_type": "click",
         "target": "Save", "value": None, "expected_result": "", "test_data": None}
    ])
    result = compile_steps([_step("Click the Save button")])
    assert len(result) == 1
    assert result[0]["action_type"] == "click"
    assert result[0]["target"] == "Save"
    mock_post.assert_called_once()


@patch("backend.compiler.OPENAI_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_multiple_steps(mock_post):
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Navigate to page", "action_type": "navigate",
         "target": "https://example.com", "value": None, "expected_result": ""},
        {"step_number": 2, "intent": "Enter name", "action_type": "type",
         "target": "Name field", "value": "Test", "expected_result": ""},
        {"step_number": 3, "intent": "Click Save", "action_type": "click",
         "target": "Save", "value": None, "expected_result": ""},
    ])
    result = compile_steps([
        _step("Navigate to page", num=1),
        _step("Enter name", num=2),
        _step("Click Save", num=3),
    ])
    assert len(result) == 3
    assert result[0]["action_type"] == "navigate"
    assert result[1]["action_type"] == "type"
    assert result[1]["value"] == "Test"
    assert result[2]["action_type"] == "click"


@patch("backend.compiler.OPENAI_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_strips_markdown_fences(mock_post):
    """LLM sometimes wraps JSON in ```json ... ``` fences."""
    steps_json = json.dumps([
        {"step_number": 1, "intent": "Click", "action_type": "click",
         "target": "OK", "value": None, "expected_result": ""}
    ])
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": f"```json\n{steps_json}\n```"}}],
        "model": "gpt-4.1-mini",
        "usage": {"total_tokens": 50},
    }
    mock_post.return_value = mock_resp
    result = compile_steps([_step("Click OK")])
    assert len(result) == 1
    assert result[0]["action_type"] == "click"


def test_no_api_key_raises_error():
    """Without OPENAI_API_KEY, compile_steps raises RuntimeError."""
    with patch("backend.compiler.OPENAI_API_KEY", ""):
        with pytest.raises(RuntimeError, match="OPENAI_API_KEY not set"):
            compile_steps([_step("Click the Save button")])


def test_llm_failure_raises_runtime_error():
    """When LLM call fails, compile_steps wraps in RuntimeError."""
    import pytest
    with patch("backend.compiler.OPENAI_API_KEY", "test-key"):
        with patch("backend.compiler.requests.post", side_effect=Exception("API down")):
            with pytest.raises(RuntimeError, match="LLM compilation failed"):
                compile_steps([_step("Click Save")])


def test_validate_compiled_step_normalizes():
    """_validate_compiled_step normalizes invalid action types."""
    result = _validate_compiled_step(1, {"action_type": "invalid_action", "intent": "test"})
    assert result["action_type"] == "click"  # default fallback
    assert result["step_number"] == 1


def test_validate_compiled_step_preserves_valid():
    result = _validate_compiled_step(1, {
        "action_type": "type", "intent": "Enter name",
        "target": "Name field", "value": "Test",
    })
    assert result["action_type"] == "type"
    assert result["value"] == "Test"


def test_intent_primary_over_misaligned_original_step():
    """When LLM reorders steps, intent (not original_step) drives override."""
    # LLM says type but original_step[0] is "navigate to https://..."
    # Without intent-primary fix, override would change type→navigate (wrong)
    result = _validate_compiled_step(
        1,
        {"action_type": "type", "intent": "input the question about the largest planet",
         "target": "chat input", "value": "What is the largest planet?"},
        original_step={"description": "Navigate to https://coldvault.ai"},
    )
    assert result["action_type"] == "type"


def test_click_before_type_prevents_input_field_collision():
    """'Click on the input field' should be click, not type."""
    # "input " substring would match type keywords, but click is checked first
    result = _validate_compiled_step(
        1,
        {"action_type": "click", "intent": "click on the chat input field",
         "target": "chat input"},
    )
    assert result["action_type"] == "click"


def test_type_still_works_with_intent():
    """Type steps with clear intent are correctly classified."""
    result = _validate_compiled_step(
        1,
        {"action_type": "navigate", "intent": "type the question about Romeo and Juliet",
         "target": "chat input", "value": "Who wrote Romeo and Juliet?"},
    )
    assert result["action_type"] == "type"


@patch("backend.compiler.OPENAI_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_endpoint(mock_post):
    from fastapi.testclient import TestClient
    from backend.main import app

    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Click Login", "action_type": "click",
         "target": "Login", "value": None, "expected_result": "Page loads"},
        {"step_number": 2, "intent": "Enter admin", "action_type": "type",
         "target": "username", "value": "admin", "expected_result": "Field filled"},
    ])
    client = TestClient(app)
    csv_content = 'description,expected_result\nClick Login,Page loads\nEnter "admin" in username,Field filled'
    r = client.post("/test-cases/compile", files={"file": ("test.csv", csv_content, "text/csv")})
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2


@patch("backend.compiler.OPENAI_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_steps_json_endpoint(mock_post):
    from fastapi.testclient import TestClient
    from backend.main import app

    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Click Login", "action_type": "click",
         "target": "Login", "value": None, "expected_result": ""},
        {"step_number": 2, "intent": "Enter admin", "action_type": "type",
         "target": "username", "value": "admin", "expected_result": ""},
    ])
    client = TestClient(app)
    steps = [
        {"step_number": 1, "description": "Click Login button", "expected_result": "Page loads"},
        {"step_number": 2, "description": 'Enter "admin" in username', "expected_result": "Field filled"},
    ]
    r = client.post("/test-cases/compile-steps", json={"steps": steps})
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2
