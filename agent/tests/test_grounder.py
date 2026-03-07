"""Tests for vision-based element grounding (TR-503)."""

import json
from unittest.mock import MagicMock, patch

import pytest

from agent.grounder import (
    GroundingResult,
    _extract_text,
    _parse_grounding_response,
    _parse_json_response,
    locate_element,
    verify_action,
)


def _mock_api_response(content: dict) -> dict:
    """Build a mock OpenAI-style API response."""
    return {
        "choices": [{
            "message": {"content": json.dumps(content)},
        }],
    }


def _mock_api_response_text(text: str) -> dict:
    return {"choices": [{"message": {"content": text}}]}


class TestParseJsonResponse:
    def test_valid_json(self):
        result = _parse_json_response('{"found": true, "x": 100}')
        assert result["found"] is True
        assert result["x"] == 100

    def test_markdown_fenced_json(self):
        text = '```json\n{"found": true, "x": 50}\n```'
        result = _parse_json_response(text)
        assert result["found"] is True
        assert result["x"] == 50

    def test_invalid_json_returns_default(self):
        result = _parse_json_response("not json", default={"error": "bad"})
        assert result == {"error": "bad"}

    def test_empty_string(self):
        result = _parse_json_response("")
        assert result == {}


class TestExtractText:
    def test_normal_response(self):
        resp = _mock_api_response_text("hello")
        assert _extract_text(resp) == "hello"

    def test_empty_choices(self):
        assert _extract_text({"choices": []}) == ""

    def test_missing_choices(self):
        assert _extract_text({}) == ""


class TestGroundingResult:
    def test_default_values(self):
        r = GroundingResult()
        assert r.found is False
        assert r.x == 0
        assert r.y == 0
        assert r.confidence == 0.0

    def test_to_dict(self):
        r = GroundingResult()
        r.found = True
        r.x = 100
        r.y = 200
        r.confidence = 0.95
        r.model_used = "gpt-4o"
        d = r.to_dict()
        assert d["found"] is True
        assert d["x"] == 100
        assert d["model_used"] == "gpt-4o"


class TestParseGroundingResponse:
    def test_successful_grounding(self):
        api_resp = _mock_api_response({
            "found": True, "x": 150, "y": 300,
            "confidence": 0.9, "element_type": "button",
            "description": "Submit button",
        })
        result = GroundingResult()
        _parse_grounding_response(api_resp, result, "gpt-4o")
        assert result.found is True
        assert result.x == 150
        assert result.y == 300
        assert result.confidence == 0.9
        assert result.model_used == "gpt-4o"

    def test_element_not_found(self):
        api_resp = _mock_api_response({
            "found": False, "x": 0, "y": 0,
            "confidence": 0.1, "description": "Element not visible",
        })
        result = GroundingResult()
        _parse_grounding_response(api_resp, result, "gpt-4o")
        assert result.found is False

    def test_api_error(self):
        result = GroundingResult()
        _parse_grounding_response({"error": "timeout"}, result, "gpt-4o")
        assert result.found is False
        assert "timeout" in result.description

    def test_empty_response(self):
        result = GroundingResult()
        _parse_grounding_response({"choices": []}, result, "gpt-4o")
        assert result.found is False
        assert "Empty response" in result.description


class TestLocateElement:
    @patch("agent.grounder._post_api")
    def test_successful_locate(self, mock_post):
        mock_post.return_value = _mock_api_response({
            "found": True, "x": 200, "y": 400,
            "confidence": 0.85, "element_type": "input",
            "description": "Username field",
        })

        result = locate_element(
            screenshot_b64="fakeb64",
            target_description="username input field",
            api_url="http://test/v1/query",
            api_key="test-key",
            model="gpt-4o",
        )
        assert result.found is True
        assert result.x == 200
        assert result.y == 400
        assert result.confidence == 0.85
        assert result.attempts == 1

    @patch("agent.grounder._post_api")
    def test_low_confidence_triggers_fallback(self, mock_post):
        # First call returns low confidence
        low_conf = _mock_api_response({
            "found": True, "x": 100, "y": 200,
            "confidence": 0.3, "element_type": "button",
            "description": "Maybe OK button",
        })
        # Fallback returns higher confidence
        high_conf = _mock_api_response({
            "found": True, "x": 105, "y": 205,
            "confidence": 0.9, "element_type": "button",
            "description": "OK button confirmed",
        })
        mock_post.side_effect = [low_conf, high_conf]

        result = locate_element(
            screenshot_b64="fakeb64",
            target_description="OK button",
            api_url="http://test/v1/query",
            api_key="key",
            model="gemini-flash",  # not the fallback model
        )
        assert result.found is True
        assert result.x == 105  # fallback coordinates
        assert result.confidence == 0.9
        assert result.attempts == 2

    @patch("agent.grounder._post_api")
    def test_not_found(self, mock_post):
        mock_post.return_value = _mock_api_response({
            "found": False, "x": 0, "y": 0,
            "confidence": 0.0, "description": "No such element",
        })

        result = locate_element(
            screenshot_b64="fakeb64",
            target_description="nonexistent button",
            api_url="http://test/v1/query",
            api_key="key",
        )
        assert result.found is False
        assert result.attempts == 1

    @patch("agent.grounder._post_api")
    def test_api_error_handled(self, mock_post):
        mock_post.side_effect = Exception("Connection refused")

        result = locate_element(
            screenshot_b64="fakeb64",
            target_description="any element",
            api_url="http://test/v1/query",
            api_key="key",
        )
        assert result.found is False
        assert "Connection refused" in result.description


class TestVerifyAction:
    @patch("agent.grounder._post_api")
    def test_verification_success(self, mock_post):
        mock_post.return_value = _mock_api_response({
            "verified": True, "confidence": 0.95,
            "description": "Login form appeared",
        })

        result = verify_action(
            before_b64="before",
            after_b64="after",
            expected_result="login form should appear",
            api_url="http://test/v1/query",
            api_key="key",
        )
        assert result["verified"] is True
        assert result["confidence"] == 0.95

    @patch("agent.grounder._post_api")
    def test_verification_failure(self, mock_post):
        mock_post.return_value = _mock_api_response({
            "verified": False, "confidence": 0.8,
            "description": "No change detected",
        })

        result = verify_action(
            before_b64="before",
            after_b64="after",
            expected_result="button should be clicked",
            api_url="http://test/v1/query",
            api_key="key",
        )
        assert result["verified"] is False

    @patch("agent.grounder._post_api")
    def test_verification_api_error(self, mock_post):
        mock_post.side_effect = Exception("API down")

        result = verify_action(
            before_b64="before",
            after_b64="after",
            expected_result="anything",
            api_url="http://test/v1/query",
            api_key="key",
        )
        assert result["verified"] is False
        assert "API down" in result["description"]
