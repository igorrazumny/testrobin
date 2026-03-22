"""Tests for POST /test-cases/compile-text — plain-text script compilation."""

from fastapi.testclient import TestClient
from backend.main import app

client = TestClient(app)


def test_compile_text_basic():
    """Multi-line text is parsed and compiled into executable steps."""
    text = "Open browser to https://chatgpt.com\nClick the message input\nType 'Hello world'\nClick Send"
    r = client.post("/test-cases/compile-text", json={"text": text, "title": "ChatGPT Test"})
    assert r.status_code == 200
    data = r.json()
    assert data["title"] == "ChatGPT Test"
    assert len(data["steps"]) == 4
    assert data["steps"][0]["action_type"] == "navigate"
    assert data["steps"][2]["action_type"] == "type"


def test_compile_text_strips_numbering():
    """Leading '1.' or '2)' prefixes are stripped before compilation."""
    text = "1. Navigate to the login page\n2) Enter username\n3. Click Login"
    r = client.post("/test-cases/compile-text", json={"text": text})
    assert r.status_code == 200
    data = r.json()
    assert len(data["steps"]) == 3
    assert data["steps"][0]["intent"] == "Navigate to the login page"
    assert data["steps"][1]["intent"] == "Enter username"


def test_compile_text_empty_returns_400():
    """Empty or whitespace-only text returns 400."""
    r = client.post("/test-cases/compile-text", json={"text": "   \n  \n  "})
    assert r.status_code == 400
    assert "error" in r.json()
