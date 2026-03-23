"""Tests for vision engine — element location + completion validation."""

import json
from unittest.mock import MagicMock, patch

from backend.grounding import (
    rank_candidates,
    score_match,
    vision_fallback,
    vision_locate,
    vision_validate_completion,
)


# --- Score match ---


def test_score_exact():
    assert score_match("Save", "Save") == 1.0


def test_score_exact_case_insensitive():
    assert score_match("save button", "Save Button") == 1.0


def test_score_containment():
    assert score_match("Save", "Click Save Now") == 0.9


def test_score_reverse_containment():
    assert score_match("Save Button Click", "Save") == 0.8


def test_score_word_overlap():
    s = score_match("material id field", "enter material number")
    assert 0 < s < 1.0


def test_score_no_match():
    assert score_match("Save", "Delete") == 0.0


def test_score_empty():
    assert score_match("", "anything") == 0.0
    assert score_match("anything", "") == 0.0


# --- Rank candidates ---


def test_rank_candidates():
    candidates = [
        {"text": "Delete record", "id": "del"},
        {"text": "Save record", "id": "save"},
        {"text": "Cancel", "id": "cancel"},
    ]
    ranked = rank_candidates("Save", candidates)
    assert ranked[0]["id"] == "save"
    assert ranked[0]["match_score"] > 0


def test_rank_candidates_uses_label():
    candidates = [
        {"text": "", "label": "Save Button", "id": "1"},
        {"text": "Delete", "label": "", "id": "2"},
    ]
    ranked = rank_candidates("Save", candidates)
    assert ranked[0]["id"] == "1"


def test_rank_candidates_empty():
    assert rank_candidates("Save", []) == []


# --- Vision fallback ---


def test_vision_fallback_no_api_key():
    with patch("backend.grounding.OPENAI_API_KEY", ""):
        result = vision_fallback("base64data", "Save button")
        assert result["found"] is False
        assert "No API key" in result.get("error", "")


def test_vision_fallback_api_call():
    mock_response = MagicMock()
    mock_response.json.return_value = {
        "choices": [{"message": {"content": json.dumps({
            "found": True,
            "description": "Blue save button top-right",
            "suggested_selector": "#save-btn",
            "element_type": "button",
            "context_text": "Save Changes",
        })}}],
    }
    mock_response.raise_for_status = MagicMock()

    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", return_value=mock_response):
        result = vision_fallback("base64data", "Save button")
        assert result["found"] is True
        assert result["suggested_selector"] == "#save-btn"
        assert result["source"] == "vision"


def test_vision_fallback_api_error():
    with patch("backend.grounding.OPENAI_API_KEY", "test-key"), \
         patch("backend.grounding.requests.post", side_effect=Exception("timeout")):
        result = vision_fallback("base64data", "Save")
        assert result["found"] is False
        assert "timeout" in result.get("error", "")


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
