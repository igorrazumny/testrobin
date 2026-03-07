"""TestRobin Agent — vision-based element grounding (TR-503).

Sends screenshots to a vision AI model and extracts element coordinates.
This is the core intelligence that lets the local agent find UI elements
without DOM access — it "sees" the screen like a human would.

Supports ColdVault API and OpenAI-compatible vision endpoints.
"""

import base64
import json
import logging
import time

import requests

from agent.config import VISION_API_KEY, VISION_API_URL, VISION_MODEL

logger = logging.getLogger("testrobin.agent")

# Prompt template for element location
LOCATE_PROMPT = """You are a UI automation assistant. Look at this screenshot and find the element described below.

Target element: {target_description}

Return ONLY a JSON object with these fields:
- "found": true/false
- "x": center x coordinate of the element (integer pixels from top-left)
- "y": center y coordinate of the element (integer pixels from top-left)
- "confidence": 0.0 to 1.0
- "element_type": what kind of UI element it is (button, input, label, etc.)
- "description": brief description of what you found

If you cannot find the element, set found=false and explain in description.
Return ONLY valid JSON, no markdown or extra text."""

# Prompt for verification (after action)
VERIFY_PROMPT = """You are a UI automation assistant. Compare these before and after screenshots.

Expected result: {expected_result}

Did the expected change occur? Return ONLY a JSON object:
- "verified": true/false
- "confidence": 0.0 to 1.0
- "description": brief explanation of what changed (or didn't)

Return ONLY valid JSON, no markdown or extra text."""

# Confidence thresholds
MIN_CONFIDENCE = 0.6
RETRY_WITH_STRONGER_THRESHOLD = 0.4

# Stronger fallback model for low-confidence results
FALLBACK_MODEL = "gpt-4o"


class GroundingResult:
    """Result of a vision-based element grounding attempt."""

    __slots__ = ("found", "x", "y", "confidence", "element_type",
                 "description", "model_used", "attempts")

    def __init__(self):
        self.found = False
        self.x = 0
        self.y = 0
        self.confidence = 0.0
        self.element_type = ""
        self.description = ""
        self.model_used = ""
        self.attempts = 0

    def to_dict(self) -> dict:
        return {
            "found": self.found,
            "x": self.x,
            "y": self.y,
            "confidence": self.confidence,
            "element_type": self.element_type,
            "description": self.description,
            "model_used": self.model_used,
            "attempts": self.attempts,
        }


def locate_element(
    screenshot_b64: str,
    target_description: str,
    api_url: str = VISION_API_URL,
    api_key: str = VISION_API_KEY,
    model: str = VISION_MODEL,
) -> GroundingResult:
    """Locate a UI element in a screenshot using vision AI.

    Sends the screenshot and target description to the vision model.
    If confidence is low, retries with a stronger fallback model.

    Args:
        screenshot_b64: Base64-encoded PNG screenshot.
        target_description: Natural language description of the target element.
        api_url: Vision API endpoint URL.
        api_key: API key for authentication.
        model: Model to use (e.g., 'gpt-4o').

    Returns:
        GroundingResult with coordinates or failure info.
    """
    result = GroundingResult()
    result.attempts = 1

    # First attempt with primary model
    response = _call_vision_api(
        screenshot_b64, target_description, api_url, api_key, model,
    )
    _parse_grounding_response(response, result, model)

    # If low confidence, retry with stronger model
    if (result.found and result.confidence < MIN_CONFIDENCE
            and model != FALLBACK_MODEL):
        logger.info("Low confidence (%.2f), retrying with %s",
                     result.confidence, FALLBACK_MODEL)
        result.attempts = 2
        fallback_response = _call_vision_api(
            screenshot_b64, target_description, api_url, api_key, FALLBACK_MODEL,
        )
        fallback_result = GroundingResult()
        _parse_grounding_response(fallback_response, fallback_result, FALLBACK_MODEL)

        # Use fallback if it's more confident
        if fallback_result.confidence > result.confidence:
            fallback_result.attempts = 2
            return fallback_result

    return result


def verify_action(
    before_b64: str,
    after_b64: str,
    expected_result: str,
    api_url: str = VISION_API_URL,
    api_key: str = VISION_API_KEY,
    model: str = VISION_MODEL,
) -> dict:
    """Verify an action's result by comparing before/after screenshots.

    Args:
        before_b64: Base64-encoded PNG screenshot before action.
        after_b64: Base64-encoded PNG screenshot after action.
        expected_result: Description of expected change.
        api_url: Vision API endpoint URL.
        api_key: API key for authentication.
        model: Model to use.

    Returns:
        Dict with 'verified', 'confidence', 'description'.
    """
    prompt = VERIFY_PROMPT.format(expected_result=expected_result)

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{before_b64}"},
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{after_b64}"},
                    },
                ],
            }
        ],
        "max_tokens": 200,
    }

    try:
        resp = _post_api(api_url, api_key, payload)
        text = _extract_text(resp)
        return _parse_json_response(text, default={"verified": False, "confidence": 0.0,
                                                     "description": "Parse error"})
    except Exception as e:
        logger.error("Verify action failed: %s", e)
        return {"verified": False, "confidence": 0.0, "description": str(e)}


def _call_vision_api(
    screenshot_b64: str,
    target_description: str,
    api_url: str,
    api_key: str,
    model: str,
) -> dict:
    """Call vision API with screenshot and grounding prompt."""
    prompt = LOCATE_PROMPT.format(target_description=target_description)

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{screenshot_b64}"},
                    },
                ],
            }
        ],
        "max_tokens": 200,
    }

    try:
        return _post_api(api_url, api_key, payload)
    except Exception as e:
        logger.error("Vision API call failed: %s", e)
        return {"error": str(e)}


def _post_api(api_url: str, api_key: str, payload: dict) -> dict:
    """POST to the vision API endpoint."""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    resp = requests.post(api_url, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    return resp.json()


def _extract_text(api_response: dict) -> str:
    """Extract text content from OpenAI-compatible API response."""
    choices = api_response.get("choices", [])
    if not choices:
        return ""
    message = choices[0].get("message", {})
    return message.get("content", "")


def _parse_json_response(text: str, default: dict | None = None) -> dict:
    """Parse JSON from model response text, handling markdown fences."""
    text = text.strip()
    # Strip markdown code fences if present
    if text.startswith("```"):
        lines = text.split("\n")
        # Remove first line (```json) and last line (```)
        lines = [l for l in lines[1:] if l.strip() != "```"]
        text = "\n".join(lines)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        logger.warning("Failed to parse JSON from model response: %s", text[:100])
        return default or {}


def _parse_grounding_response(api_response: dict, result: GroundingResult, model: str):
    """Parse the vision API response into a GroundingResult."""
    result.model_used = model

    if "error" in api_response:
        result.found = False
        result.description = api_response["error"]
        return

    text = _extract_text(api_response)
    if not text:
        result.found = False
        result.description = "Empty response from vision model"
        return

    parsed = _parse_json_response(text)
    result.found = parsed.get("found", False)
    result.x = int(parsed.get("x", 0))
    result.y = int(parsed.get("y", 0))
    result.confidence = float(parsed.get("confidence", 0.0))
    result.element_type = parsed.get("element_type", "")
    result.description = parsed.get("description", "")
