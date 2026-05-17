"""Tests for step compiler (LLM-based, no rule fallback)."""

import json
from unittest.mock import patch, MagicMock

import pytest

from backend.compiler import compile_steps, _merge_parsed_pairs, _validate_compiled_step


def _step(desc, expected="", data=None, num=1):
    return {"step_number": num, "description": desc, "expected_result": expected, "test_data": data}


def _mock_llm_response(steps):
    """Build a mock requests.Response matching the ColdVault Platform
    /api/v1/inference response shape (REQ-041).

    Platform returns {response: "..."} — NOT OpenAI's
    {choices: [{message: {content: ...}}]}. Resolved model id comes back
    in the X-Resolved-Model-Id response header (REQ-067)."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {"response": json.dumps(steps)}
    mock_resp.headers = {"X-Resolved-Model-Id": "claude-opus-4-7"}
    return mock_resp


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_single_step(mock_post):
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Click the Save button", "action_type": "click",
         "confidence": "high", "target": "Save", "value": None, "expected_result": ""}
    ])
    result = compile_steps([_step("Click the Save button")])
    assert len(result) == 1
    assert result[0]["action_type"] == "click"
    assert result[0]["target"] == "Save"
    assert result[0]["confidence"] == "high"
    mock_post.assert_called_once()


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_multiple_steps(mock_post):
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Navigate to page", "action_type": "navigate",
         "confidence": "high", "target": "https://example.com", "value": None, "expected_result": ""},
        {"step_number": 2, "intent": "Enter name", "action_type": "type",
         "confidence": "high", "target": "Name field", "value": "Test", "expected_result": ""},
        {"step_number": 3, "intent": "Click Save", "action_type": "click",
         "confidence": "high", "target": "Save", "value": None, "expected_result": ""},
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


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_strips_markdown_fences(mock_post):
    """LLM sometimes wraps JSON in ```json ... ``` fences."""
    steps_json = json.dumps([
        {"step_number": 1, "intent": "Click", "action_type": "click",
         "confidence": "high", "target": "OK", "value": None, "expected_result": ""}
    ])
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    # Platform returns {response: "..."} not OpenAI's choices/message/content (REQ-041)
    mock_resp.json.return_value = {"response": f"```json\n{steps_json}\n```"}
    mock_resp.headers = {"X-Resolved-Model-Id": "openai-gpt"}
    mock_post.return_value = mock_resp
    result = compile_steps([_step("Click OK")])
    assert len(result) == 1
    assert result[0]["action_type"] == "click"


def test_no_api_key_raises_error():
    """Without COLDVAULT_API_KEY, compile_steps raises RuntimeError."""
    with patch("backend.compiler.COLDVAULT_API_KEY", ""):
        with pytest.raises(RuntimeError, match="COLDVAULT_API_KEY not set"):
            compile_steps([_step("Click the Save button")])


def test_llm_failure_raises_runtime_error():
    """When LLM call fails, compile_steps wraps in RuntimeError."""
    with patch("backend.compiler.COLDVAULT_API_KEY", "test-key"):
        with patch("backend.compiler.requests.post", side_effect=Exception("API down")):
            with pytest.raises(RuntimeError, match="LLM compilation failed"):
                compile_steps([_step("Click Save")])


def test_validate_invalid_action_type_raises():
    """Invalid action_type from LLM raises RuntimeError."""
    with pytest.raises(RuntimeError, match="invalid action_type"):
        _validate_compiled_step(1, {"action_type": "invalid_action", "intent": "test"})


def test_validate_missing_action_type_raises():
    """Missing action_type from LLM raises RuntimeError."""
    with pytest.raises(RuntimeError, match="invalid action_type"):
        _validate_compiled_step(1, {"intent": "test"})


def test_validate_preserves_llm_action_type():
    """LLM's action_type is trusted — no keyword override."""
    result = _validate_compiled_step(1, {
        "action_type": "type", "intent": "Enter name",
        "target": "Name field", "value": "Test", "confidence": "high",
    })
    assert result["action_type"] == "type"
    assert result["value"] == "Test"
    assert result["confidence"] == "high"


def test_validate_no_keyword_override():
    """LLM action_type is NOT overridden by keywords in intent."""
    # LLM says navigate for "input the question" — we trust LLM now
    # (previously keyword override would change this to type)
    result = _validate_compiled_step(1, {
        "action_type": "navigate", "intent": "input the question about planets",
        "target": "https://coldvault.ai", "confidence": "high",
    })
    assert result["action_type"] == "navigate"  # LLM trusted


def test_validate_missing_confidence_defaults_to_low():
    """Missing confidence from LLM defaults to low, not high."""
    result = _validate_compiled_step(1, {
        "action_type": "click", "intent": "Click something",
        "target": "button",
    })
    assert result["confidence"] == "low"
    assert result["ambiguity"] is not None
    assert result["suggestion"] is not None


def test_validate_low_confidence_enforces_suggestion_ambiguity():
    """Low confidence steps get suggestion + ambiguity even if LLM omits them."""
    result = _validate_compiled_step(1, {
        "action_type": "click", "intent": "do something",
        "target": "element", "confidence": "low",
    })
    assert result["suggestion"] is not None
    assert result["ambiguity"] is not None


def test_validate_low_confidence_preserved():
    """Low confidence steps pass through with suggestion and ambiguity."""
    result = _validate_compiled_step(1, {
        "action_type": "click", "intent": "interact with the form",
        "target": "form", "confidence": "low",
        "suggestion": "Try: Click the Submit button",
        "ambiguity": "Unclear which form element to interact with",
    })
    assert result["confidence"] == "low"
    assert result["suggestion"] == "Try: Click the Submit button"
    assert result["ambiguity"] == "Unclear which form element to interact with"


def test_validate_navigate_without_url_marked_ambiguous():
    """Navigate step without URL is marked as low confidence, not silently changed."""
    result = _validate_compiled_step(1, {
        "action_type": "navigate", "intent": "go to the settings page",
        "target": "settings page", "confidence": "high",
    })
    assert result["confidence"] == "low"
    assert result["ambiguity"] is not None
    assert result["suggestion"] is not None
    assert result["action_type"] == "navigate"  # not silently changed to click


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_endpoint(mock_post):
    from fastapi.testclient import TestClient
    from backend.main import app

    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Click Login", "action_type": "click",
         "confidence": "high", "target": "Login", "value": None, "expected_result": "Page loads"},
        {"step_number": 2, "intent": "Enter admin", "action_type": "type",
         "confidence": "high", "target": "username", "value": "admin", "expected_result": "Field filled"},
    ])
    client = TestClient(app)
    csv_content = 'description,expected_result\nClick Login,Page loads\nEnter "admin" in username,Field filled'
    r = client.post("/test-cases/compile", files={"file": ("test.csv", csv_content, "text/csv")})
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 2


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_steps_json_endpoint(mock_post):
    from fastapi.testclient import TestClient
    from backend.main import app

    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Click Login", "action_type": "click",
         "confidence": "high", "target": "Login", "value": None, "expected_result": ""},
        {"step_number": 2, "intent": "Enter admin", "action_type": "type",
         "confidence": "high", "target": "username", "value": "admin", "expected_result": ""},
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


# --- REQ-034: compiler-side merge of click+type pairs ----------------------


def test_req034_merge_parsed_pairs_basic():
    parsed = [
        {"step_number": 1, "description": "Click on the chat input field with placeholder \"Ask me anything...\"",
         "expected_result": "input focused", "test_data": None},
        {"step_number": 2, "description": "Type \"What is the largest planet?\"",
         "expected_result": "text appears", "test_data": "Jupiter"},
    ]
    out = _merge_parsed_pairs(parsed)
    assert len(out) == 1
    merged = out[0]
    assert merged["step_number"] == 1
    assert "Type \"What is the largest planet?\"" in merged["description"]
    assert "in" in merged["description"]
    assert "chat input field" in merged["description"]
    # Type-step's expected_result and test_data are preserved (dominant intent)
    assert merged["expected_result"] == "text appears"
    assert merged["test_data"] == "Jupiter"


def test_req034_merge_parsed_pairs_renumbers():
    parsed = [
        {"step_number": 1, "description": "Navigate to grok.com", "expected_result": "", "test_data": None},
        {"step_number": 2, "description": "Click on the chat input", "expected_result": "", "test_data": None},
        {"step_number": 3, "description": "Type 'hello'", "expected_result": "", "test_data": None},
        {"step_number": 4, "description": "Click the Send button", "expected_result": "", "test_data": None},
    ]
    out = _merge_parsed_pairs(parsed)
    assert len(out) == 3
    # Renumbered 1, 2, 3 — no gap from the merge
    assert [s["step_number"] for s in out] == [1, 2, 3]
    assert out[0]["description"] == "Navigate to grok.com"
    assert "Type 'hello'" in out[1]["description"]
    assert out[2]["description"] == "Click the Send button"


def test_req034_merge_parsed_pairs_17_step_grok_to_14():
    """Same script REQ-034 already exercised in agent_orchestrator tests, here at parsed-step level."""
    parsed = [
        {"step_number": 1, "description": "Navigate to grok.com", "expected_result": "", "test_data": None},
        {"step_number": 2, "description": "Click on the chat input field with placeholder \"Ask me anything...\"", "expected_result": "", "test_data": None},
        {"step_number": 3, "description": "Type \"What is the largest planet in our solar system?\"", "expected_result": "", "test_data": None},
        {"step_number": 4, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 5, "description": "Wait for the AI response to appear", "expected_result": "", "test_data": None},
        {"step_number": 6, "description": "Verify the response mentions \"Jupiter\"", "expected_result": "", "test_data": None},
        {"step_number": 7, "description": "Click on the chat input field with placeholder \"Ask me anything...\"", "expected_result": "", "test_data": None},
        {"step_number": 8, "description": "Type \"Who wrote Romeo and Juliet?\"", "expected_result": "", "test_data": None},
        {"step_number": 9, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 10, "description": "Wait for the AI response to appear", "expected_result": "", "test_data": None},
        {"step_number": 11, "description": "Verify the response mentions \"Shakespeare\"", "expected_result": "", "test_data": None},
        {"step_number": 12, "description": "Navigate to https://chatgpt.com", "expected_result": "", "test_data": None},
        {"step_number": 13, "description": "Click on the chat input field", "expected_result": "", "test_data": None},
        {"step_number": 14, "description": "Type \"What is the speed of light in km/s?\"", "expected_result": "", "test_data": None},
        {"step_number": 15, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 16, "description": "Wait for the AI response to appear", "expected_result": "", "test_data": None},
        {"step_number": 17, "description": "Verify the response mentions \"299\"", "expected_result": "", "test_data": None},
    ]
    out = _merge_parsed_pairs(parsed)
    # 3 pairs merged → 17 - 3 = 14
    assert len(out) == 14
    assert [s["step_number"] for s in out] == list(range(1, 15))


def test_req034_merge_parsed_click_button_not_merged():
    parsed = [
        {"step_number": 1, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 2, "description": "Type 'next'", "expected_result": "", "test_data": None},
    ]
    out = _merge_parsed_pairs(parsed)
    assert len(out) == 2  # not an input target — pass through


def test_req034_merge_parsed_empty_list():
    assert _merge_parsed_pairs([]) == []


def test_req034_merge_parsed_single_step():
    parsed = [{"step_number": 1, "description": "Navigate to x.com", "expected_result": "", "test_data": None}]
    out = _merge_parsed_pairs(parsed)
    assert len(out) == 1
    assert out[0]["description"] == "Navigate to x.com"


def test_req034_merge_parsed_does_not_mutate_caller():
    """REQ-034: _merge_parsed_pairs MUST NOT mutate caller dicts.

    The renumber pass would otherwise rewrite step_number on the caller's
    list. Confirms shallow-copy via dict(cur) before any field touches it.
    """
    original = [
        {"step_number": 1, "description": "Navigate to x.com", "expected_result": "a", "test_data": None},
        {"step_number": 2, "description": "Click on the chat input", "expected_result": "b", "test_data": None},
        {"step_number": 3, "description": "Type 'hi'", "expected_result": "c", "test_data": "hi"},
        {"step_number": 4, "description": "Click the Send button", "expected_result": "d", "test_data": None},
    ]
    snapshot = [dict(s) for s in original]
    _merge_parsed_pairs(original)
    # Caller's original list is unchanged after the merge call.
    assert original == snapshot, "merge mutated caller data"


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_req034_compile_steps_integration_17_to_14(mock_post):
    """REQ-034 integration: compile_steps fed the 17-step grok script must
    invoke the LLM with a 14-step pre-merged input, AND return 14 compiled
    steps numbered 1..14. This test covers the whole chain:
    it exercises the full path: parse -> merge -> LLM -> validate -> return.
    """
    # The 17-step script as parsed_steps (what /test-cases/compile-text would feed in).
    parsed = [
        {"step_number": 1, "description": "Navigate to grok.com", "expected_result": "", "test_data": None},
        {"step_number": 2, "description": "Click on the chat input field with placeholder \"Ask me anything...\"", "expected_result": "", "test_data": None},
        {"step_number": 3, "description": "Type \"What is the largest planet in our solar system?\"", "expected_result": "", "test_data": None},
        {"step_number": 4, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 5, "description": "Wait for the AI response to appear", "expected_result": "", "test_data": None},
        {"step_number": 6, "description": "Verify the response mentions \"Jupiter\"", "expected_result": "", "test_data": None},
        {"step_number": 7, "description": "Click on the chat input field with placeholder \"Ask me anything...\"", "expected_result": "", "test_data": None},
        {"step_number": 8, "description": "Type \"Who wrote Romeo and Juliet?\"", "expected_result": "", "test_data": None},
        {"step_number": 9, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 10, "description": "Wait for the AI response to appear", "expected_result": "", "test_data": None},
        {"step_number": 11, "description": "Verify the response mentions \"Shakespeare\"", "expected_result": "", "test_data": None},
        {"step_number": 12, "description": "Navigate to https://chatgpt.com", "expected_result": "", "test_data": None},
        {"step_number": 13, "description": "Click on the chat input field", "expected_result": "", "test_data": None},
        {"step_number": 14, "description": "Type \"What is the speed of light in km/s?\"", "expected_result": "", "test_data": None},
        {"step_number": 15, "description": "Click the Send button", "expected_result": "", "test_data": None},
        {"step_number": 16, "description": "Wait for the AI response to appear", "expected_result": "", "test_data": None},
        {"step_number": 17, "description": "Verify the response mentions \"299\"", "expected_result": "", "test_data": None},
    ]

    # Mock LLM returning 14 compiled steps with valid action_types.
    llm_steps = [
        {"step_number": i + 1, "intent": f"step {i+1}", "action_type": "type" if i in (1, 5, 10) else "navigate" if i in (0, 9) else "click" if i in (2, 6, 11) else "wait" if i in (3, 7, 12) else "verify",
         "confidence": "high", "target": "https://x.com" if i in (0, 9) else "x", "value": None,
         "expected_result": "", "test_data": None}
        for i in range(14)
    ]
    mock_post.return_value = _mock_llm_response(llm_steps)

    result = compile_steps(parsed)

    # The LLM was called once with 14-line pre-merged input (not 17).
    assert mock_post.call_count == 1
    posted_body = mock_post.call_args[1]["json"]
    user_msg = posted_body["messages"][1]["content"]
    # Count numbered lines: "1. ..." through "14. ..." should all appear; "15. ..." should not.
    for n in range(1, 15):
        assert f"\n{n}. " in user_msg, f"step {n} missing from LLM input"
    assert "\n15. " not in user_msg, "step 15 should not be present (only 14 after merge)"

    # The compiler returned 14 validated compiled steps numbered 1..14.
    assert len(result) == 14
    assert [s["step_number"] for s in result] == list(range(1, 15))


# --- REQ-041: ColdVault Platform routing assertions ---


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_req041_calls_platform_not_openai(mock_post):
    """REQ-041: compile_steps MUST hit ColdVault Platform, not api.openai.com."""
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "x", "action_type": "click", "confidence": "high",
         "target": "x", "value": None, "expected_result": "", "test_data": None},
    ])
    compile_steps([_step("Click X")])
    url = mock_post.call_args[0][0]
    assert "api.coldvault.ai" in url, f"expected coldvault Platform, got {url}"
    assert "/api/v1/inference" in url, f"expected /api/v1/inference, got {url}"
    assert "openai.com" not in url


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key-zzz")
@patch("backend.compiler.requests.post")
def test_req041_authorization_uses_coldvault_key(mock_post):
    """REQ-041: Authorization header MUST be Bearer COLDVAULT_API_KEY."""
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "x", "action_type": "click", "confidence": "high",
         "target": "x", "value": None, "expected_result": "", "test_data": None},
    ])
    compile_steps([_step("Click X")])
    headers = mock_post.call_args[1]["headers"]
    assert headers["Authorization"] == "Bearer test-key-zzz"


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.COMPILE_MODEL", "openai-gpt")
@patch("backend.compiler.requests.post")
def test_req041_default_model_is_canonical_name(mock_post):
    """REQ-041: default model is the Platform canonical name 'openai-gpt'.

    NOT the OpenAI versioned name 'gpt-5.4' — Platform handles versioning per REQ-022.
    """
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "x", "action_type": "click", "confidence": "high",
         "target": "x", "value": None, "expected_result": "", "test_data": None},
    ])
    compile_steps([_step("Click X")])
    body = mock_post.call_args[1]["json"]
    assert body["model"] == "openai-gpt"


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.COMPILE_MODEL", "anthropic-opus")
@patch("backend.compiler.requests.post")
def test_req041_compile_model_env_var_honored(mock_post):
    """REQ-041: COMPILE_MODEL env var picks any Platform canonical model."""
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "x", "action_type": "click", "confidence": "high",
         "target": "x", "value": None, "expected_result": "", "test_data": None},
    ])
    compile_steps([_step("Click X")])
    body = mock_post.call_args[1]["json"]
    assert body["model"] == "anthropic-opus"


@patch("backend.compiler.COLDVAULT_API_URL", "https://api-val.coldvault.ai")
@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_req041_url_is_configurable(mock_post):
    """REQ-041: COLDVAULT_API_URL env var lets us point at val/staging."""
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "x", "action_type": "click", "confidence": "high",
         "target": "x", "value": None, "expected_result": "", "test_data": None},
    ])
    compile_steps([_step("Click X")])
    url = mock_post.call_args[0][0]
    assert url == "https://api-val.coldvault.ai/api/v1/inference"
