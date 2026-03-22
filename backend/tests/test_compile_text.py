"""Tests for POST /test-cases/compile-text — plain-text script compilation."""

import json
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient
from backend.main import app

client = TestClient(app)


def _mock_llm_response(steps):
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(steps)}}],
        "model": "gemini-2.5-flash",
        "usage": {"total_tokens": 100},
    }
    return mock_resp


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_text_basic(mock_post):
    """Multi-line text is parsed and compiled into executable steps."""
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Open browser", "action_type": "navigate",
         "target": "https://chatgpt.com", "value": None, "expected_result": ""},
        {"step_number": 2, "intent": "Click input", "action_type": "click",
         "target": "message input", "value": None, "expected_result": ""},
        {"step_number": 3, "intent": "Type text", "action_type": "type",
         "target": "message input", "value": "Hello world", "expected_result": ""},
        {"step_number": 4, "intent": "Click Send", "action_type": "click",
         "target": "Send", "value": None, "expected_result": ""},
    ])
    text = "Open browser to https://chatgpt.com\nClick the message input\nType 'Hello world'\nClick Send"
    r = client.post("/test-cases/compile-text", json={"text": text, "title": "ChatGPT Test"})
    assert r.status_code == 200
    data = r.json()
    assert data["title"] == "ChatGPT Test"
    assert len(data["steps"]) == 4


@patch("backend.compiler.COLDVAULT_API_KEY", "test-key")
@patch("backend.compiler.requests.post")
def test_compile_text_strips_numbering(mock_post):
    """Leading '1.' or '2)' prefixes are stripped before compilation."""
    mock_post.return_value = _mock_llm_response([
        {"step_number": 1, "intent": "Navigate to the login page", "action_type": "navigate",
         "target": "login page", "value": None, "expected_result": ""},
        {"step_number": 2, "intent": "Enter username", "action_type": "type",
         "target": "username", "value": None, "expected_result": ""},
        {"step_number": 3, "intent": "Click Login", "action_type": "click",
         "target": "Login", "value": None, "expected_result": ""},
    ])
    text = "1. Navigate to the login page\n2) Enter username\n3. Click Login"
    r = client.post("/test-cases/compile-text", json={"text": text})
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 3


def test_compile_text_empty_returns_400():
    """Empty or whitespace-only text returns 400."""
    r = client.post("/test-cases/compile-text", json={"text": "   \n  \n  "})
    assert r.status_code == 400
    assert "error" in r.json()
