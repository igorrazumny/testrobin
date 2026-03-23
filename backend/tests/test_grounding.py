"""Tests for element grounding engine (TR-203)."""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from backend.grounding import (
    _cache_key,
    _extract_origin,
    get_cache_stats,
    learn_selector,
    lookup_selector,
    rank_candidates,
    record_failure,
    score_match,
    vision_fallback,
    vision_locate,
    vision_validate_completion,
)


# --- Origin extraction ---


def test_extract_origin_https():
    assert _extract_origin("https://pkm.emerson.com/app/page") == "https://pkm.emerson.com"


def test_extract_origin_http():
    assert _extract_origin("http://localhost:3000/test") == "http://localhost:3000"


def test_extract_origin_no_path():
    assert _extract_origin("https://example.com") == "https://example.com"


def test_extract_origin_fallback():
    assert _extract_origin("not-a-url") == "not-a-url"


# --- Cache key ---


def test_cache_key_format():
    key = _cache_key("https://pkm.emerson.com/page", "Save button")
    assert key == "https://pkm.emerson.com::save button"


def test_cache_key_normalizes_whitespace():
    key = _cache_key("https://app.com/x", "  Material ID  ")
    assert key == "https://app.com::material id"


# --- Selector learning + lookup ---


def _with_temp_cache(fn):
    """Run fn with a temporary grounding cache file."""
    import backend.grounding as mod
    old_path = mod.GROUNDING_CACHE_PATH
    old_cache = mod._selector_cache
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            mod.GROUNDING_CACHE_PATH = Path(tmpdir) / "cache.json"
            mod._selector_cache = None
            fn()
    finally:
        mod.GROUNDING_CACHE_PATH = old_path
        mod._selector_cache = old_cache


def test_learn_and_lookup():
    def _test():
        learn_selector("https://app.com/p", "Save", "#save-btn", "css_id")
        entry = lookup_selector("https://app.com/p", "Save")
        assert entry is not None
        assert entry["selector"] == "#save-btn"
        assert entry["strategy"] == "css_id"
        assert entry["successes"] == 1
    _with_temp_cache(_test)


def test_lookup_miss():
    def _test():
        entry = lookup_selector("https://app.com/p", "Nonexistent")
        assert entry is None
    _with_temp_cache(_test)


def test_learn_increments_success():
    def _test():
        learn_selector("https://app.com", "Btn", "#b", "id")
        learn_selector("https://app.com", "Btn", "#b", "id")
        entry = lookup_selector("https://app.com", "Btn")
        assert entry["successes"] == 2
        assert entry["confidence"] == 1.0  # capped at 1.0
    _with_temp_cache(_test)


def test_learn_replaces_higher_confidence():
    def _test():
        learn_selector("https://a.com", "X", "#old", "id", confidence=0.5)
        learn_selector("https://a.com", "X", "#new", "aria", confidence=0.9)
        entry = lookup_selector("https://a.com", "X")
        assert entry["selector"] == "#new"
    _with_temp_cache(_test)


def test_learn_keeps_better_existing():
    def _test():
        learn_selector("https://a.com", "X", "#good", "id", confidence=0.9)
        learn_selector("https://a.com", "X", "#worse", "text", confidence=0.3)
        entry = lookup_selector("https://a.com", "X")
        assert entry["selector"] == "#good"
    _with_temp_cache(_test)


# --- Failure recording ---


def test_record_failure_reduces_confidence():
    def _test():
        learn_selector("https://a.com", "F", "#f", "id", confidence=0.8)
        record_failure("https://a.com", "F")
        entry = lookup_selector("https://a.com", "F")
        assert entry is not None
        assert entry["confidence"] < 0.8
    _with_temp_cache(_test)


def test_record_failure_removes_bad_entry():
    def _test():
        learn_selector("https://a.com", "Bad", "#bad", "id", confidence=0.2)
        for _ in range(5):
            record_failure("https://a.com", "Bad")
        entry = lookup_selector("https://a.com", "Bad")
        assert entry is None
    _with_temp_cache(_test)


def test_record_failure_no_entry():
    def _test():
        # Should not raise
        record_failure("https://a.com", "Missing")
    _with_temp_cache(_test)


# --- Cache stats ---


def test_cache_stats_empty():
    def _test():
        stats = get_cache_stats()
        assert stats["total_entries"] == 0
        assert stats["avg_confidence"] == 0
    _with_temp_cache(_test)


def test_cache_stats_with_entries():
    def _test():
        learn_selector("https://a.com", "A", "#a", "id")
        learn_selector("https://b.com", "B", "#b", "id")
        stats = get_cache_stats()
        assert stats["total_entries"] == 2
        assert len(stats["origins"]) == 2
    _with_temp_cache(_test)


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


# --- API endpoints ---


def test_grounding_lookup_endpoint():
    def _test():
        from fastapi.testclient import TestClient
        from backend.main import app

        client = TestClient(app)
        r = client.post("/grounding/lookup", json={
            "app_url": "https://nonexistent.com",
            "target": "whatever",
        })
        assert r.status_code == 200
        assert r.json()["found"] is False
    _with_temp_cache(_test)


def test_grounding_vision_size_limit():
    def _test():
        from fastapi.testclient import TestClient
        from backend.main import app

        client = TestClient(app)
        # Send oversized screenshot (> 10 MB base64) — Pydantic rejects at validation
        huge = "A" * (10 * 1024 * 1024 + 1)
        r = client.post("/grounding/vision", json={
            "screenshot_b64": huge,
            "target": "Save button",
        })
        assert r.status_code == 422  # Pydantic validation error
    _with_temp_cache(_test)


def test_grounding_stats_endpoint():
    def _test():
        from fastapi.testclient import TestClient
        from backend.main import app

        client = TestClient(app)
        r = client.get("/grounding/stats")
        assert r.status_code == 200
        assert "total_entries" in r.json()
    _with_temp_cache(_test)
