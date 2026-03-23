"""Tests for vision engine — element location + completion validation."""

import json
from unittest.mock import MagicMock, patch

from backend.grounding import (
    vision_locate,
    vision_validate_completion,
)


# --- Vision locate (coordinate-based) ---


def test_vision_locate_found():
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "found": True, "x": 450, "y": 320,
            "confidence": 0.92, "description": "Text input with placeholder",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response):
        result = vision_locate("base64data", "Ask me anything input",
                               viewport={"width": 1440, "height": 900})
        assert result["found"] is True
        assert result["x"] == 450
        assert result["y"] == 320
        assert result["confidence"] == 0.92


def test_vision_locate_not_found():
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "found": False, "hint": "below",
            "confidence": 0.8, "description": "Element likely below fold",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response):
        result = vision_locate("base64data", "Submit button")
        assert result["found"] is False
        assert result["hint"] == "below"


def test_vision_locate_dpr_scaling():
    """Prompt uses physical pixel dimensions (CSS * DPR) for Retina displays."""
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "found": True, "x": 900, "y": 640,
            "confidence": 0.90, "description": "Button found",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response) as mock_post:
        result = vision_locate("base64data", "Login button",
                               viewport={"width": 1440, "height": 900,
                                          "devicePixelRatio": 2})
        assert result["found"] is True
        assert result["x"] == 900
        assert result["y"] == 640
        # Verify prompt contains physical pixel dimensions
        call_body = mock_post.call_args[1]["json"]
        prompt_text = call_body["messages"][0]["content"][0]["text"]
        assert "2880x1800" in prompt_text


def test_vision_locate_no_api_key():
    with patch("backend.grounding.OPENAI_API_KEY", ""):
        result = vision_locate("base64data", "Some button")
        assert result["found"] is False
        assert "No API key" in result.get("error", "")


def test_vision_locate_api_error():
    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", side_effect=Exception("connection reset")):
        result = vision_locate("base64data", "Save")
        assert result["found"] is False
        assert "connection reset" in result.get("error", "")


# --- AI Completion Validation (streaming detection) ---


def test_validate_completion_streaming_returns_fail():
    """AI should return FAIL when response is still being streamed."""
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "result": "FAIL",
            "confidence": 0.92,
            "reasoning": "Text is still being generated — visible typing cursor and incomplete sentence",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response):
        result = vision_validate_completion(
            "screenshot_b64", "Wait for AI response",
            "AI generates a complete response",
            baseline_b64="before_b64",
        )
        assert result["complete"] is False
        assert "streaming" in result["reason"].lower() or "FAIL" in result["reason"]


def test_validate_completion_complete_returns_pass():
    """AI should return PASS when response is fully rendered."""
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "result": "PASS",
            "confidence": 0.95,
            "reasoning": "Complete response visible with full paragraphs and conclusion",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response):
        result = vision_validate_completion(
            "screenshot_b64", "Wait for AI response",
            "AI generates a complete response",
            baseline_b64="before_b64",
        )
        assert result["complete"] is True


def test_validate_completion_low_confidence_returns_none():
    """Low confidence should return complete=None for HITL escalation."""
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "result": "PASS",
            "confidence": 0.6,
            "reasoning": "Unclear if response is complete or still generating",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response):
        # No baseline_b64 — tests single-screenshot fallback path
        result = vision_validate_completion(
            "screenshot_b64", "Wait for AI response",
            "AI generates a complete response",
        )
        assert result["complete"] is None
        assert "low confidence" in result["reason"]


def test_validate_completion_no_api_key():
    """Without API key, assume complete (pass-through)."""
    with patch("backend.grounding.OPENAI_API_KEY", ""):
        result = vision_validate_completion(
            "screenshot_b64", "Wait for response", "Response appears",
        )
        assert result["complete"] is True
