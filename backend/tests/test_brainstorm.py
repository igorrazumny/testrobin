"""Tests for ColdVault brainstorm integration (TR-605)."""

import json
from unittest.mock import MagicMock, patch

from backend.brainstorm import _fallback_suggestions, ask_brainstorm


# --- Fallback suggestions ---


def test_fallback_element_not_found():
    result = _fallback_suggestions(
        "Click save button", "Save", "click",
        ["element_not_found: Save button"]
    )
    assert len(result["suggestions"]) >= 2
    assert result["source"] == "fallback"
    assert any("broader" in s["approach"].lower() or "wait" in s["approach"].lower()
               for s in result["suggestions"])


def test_fallback_timeout():
    result = _fallback_suggestions(
        "Click element", "Submit", "click",
        ["timeout waiting for response"]
    )
    assert any("scroll" in s["approach"].lower() or "wait" in s["approach"].lower()
               for s in result["suggestions"])


def test_fallback_click_suggests_keyboard():
    result = _fallback_suggestions(
        "Click dropdown", "Options", "click", ["generic error"]
    )
    assert any(s["action_type"] == "type" for s in result["suggestions"])


def test_fallback_type_suggests_click_first():
    result = _fallback_suggestions(
        "Type in field", "Material ID", "type", ["input failed"]
    )
    assert any(s["action_type"] == "click" for s in result["suggestions"])


def test_fallback_generic():
    result = _fallback_suggestions(
        "Verify result", "Status", "verify", []
    )
    assert len(result["suggestions"]) >= 1
    assert "analysis" in result


# --- ask_brainstorm without API key ---


def test_ask_brainstorm_no_key():
    result = ask_brainstorm(
        step_description="Click save",
        target="Save button",
        action_type="click",
        error_history=["element_not_found"],
    )
    assert result["source"] == "fallback"
    assert len(result["suggestions"]) >= 1


# --- ask_brainstorm with API key ---


def test_ask_brainstorm_llm():
    llm_response = {
        "suggestions": [
            {
                "approach": "Try clicking by coordinates",
                "action_type": "click",
                "target": "Save (200, 500)",
                "confidence": 0.7,
                "reasoning": "Direct coordinate click",
            }
        ],
        "analysis": "Button might have dynamic ID",
    }
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "choices": [{"message": {"content": json.dumps(llm_response)}}]
    }
    mock_resp.raise_for_status = MagicMock()

    with patch("backend.brainstorm.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.brainstorm.requests.post", return_value=mock_resp):
        result = ask_brainstorm(
            step_description="Click save",
            target="Save button",
            action_type="click",
            error_history=["element_not_found"],
        )
        assert result["source"] == "brainstorm"
        assert len(result["suggestions"]) == 1
        assert result["suggestions"][0]["confidence"] == 0.7


def test_ask_brainstorm_api_fallback():
    with patch("backend.brainstorm.COLDVAULT_API_KEY", "test-key"), \
         patch("backend.brainstorm.requests.post", side_effect=Exception("API error")):
        result = ask_brainstorm(
            step_description="Click save",
            target="Save button",
            action_type="click",
            error_history=["timeout"],
        )
        assert result["source"] == "fallback"


# --- API endpoint ---


def test_brainstorm_endpoint():
    from fastapi.testclient import TestClient
    from backend.main import app

    client = TestClient(app)
    r = client.post("/brainstorm", json={
        "step_description": "Click the save button",
        "target": "Save",
        "action_type": "click",
        "error_history": ["element_not_found"],
    })
    assert r.status_code == 200
    data = r.json()
    assert "suggestions" in data
    assert len(data["suggestions"]) >= 1
