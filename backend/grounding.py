"""TestRobin Vision Engine — AI-based element location + completion validation."""

import json
import logging
import os

import requests

logger = logging.getLogger("testrobin")

# OpenAI direct API (default provider for AI validation)
OPENAI_API_URL = "https://api.openai.com/v1"
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_MODEL = os.getenv("TESTROBIN_OPENAI_MODEL", "gpt-5.4")

COLDVAULT_URL = os.getenv("COLDVAULT_URL", "https://coldvault.ai")
COLDVAULT_API_KEY = os.getenv("COLDVAULT_API_KEY", "")

# xAI direct API for Grok (light judge model)
XAI_API_URL = "https://api.x.ai/v1"
XAI_API_KEY = os.getenv("XAI_API_KEY", "")


# --- Vision-Based Element Location ---


VISION_LOCATE_PROMPT = """You are TestRobin's element location assistant. Given a screenshot of a web \
application, find the UI element described below and return its center pixel coordinates.

{context}\
Target element: {target}
Action to perform: {action_type}
Step intent: {intent}

The screenshot is {width}x{height} pixels.

If the element IS visible, return:
{{"found": true, "x": <center_x>, "y": <center_y>,
  "confidence": 0.0-1.0, "description": "what you found"}}

If NOT visible in the current viewport, return:
{{"found": false, "hint": "below"|"above"|"left"|"right",
  "confidence": 0.0-1.0, "description": "why you think it is off-screen"}}

Rules:
- Coordinates must be within screenshot bounds (0 to {width} for x, 0 to {height} for y)
- For input fields: return center of the input box, not the label
- For buttons: return center of the clickable area
- If multiple matches: prefer the one most relevant to the step intent
- If partially visible at an edge: found=false with a direction hint
JSON only — no markdown."""


def _safe_format(template: str, **kwargs) -> str:
    """Format a template with user-supplied values, escaping braces in values."""
    safe = {k: str(v).replace("{", "{{").replace("}", "}}") for k, v in kwargs.items()}
    return template.format(**safe)


def vision_locate(screenshot_b64: str, target: str,
                  action_type: str = "click", intent: str = "",
                  viewport: dict | None = None,
                  context: str = "") -> dict:
    """Use AI vision to locate an element on screen and return pixel coordinates."""
    if not OPENAI_API_KEY:
        return {"found": False, "error": "No API key configured"}

    vp = viewport or {}
    css_width = vp.get("width", 1920)
    css_height = vp.get("height", 1080)
    dpr = vp.get("devicePixelRatio", 1) or 1
    # Use physical pixel dimensions in prompt to match actual screenshot resolution
    # (captureVisibleTab captures at DPR resolution)
    img_width = int(css_width * dpr)
    img_height = int(css_height * dpr)
    ctx = f"{context}\n\n" if context else ""

    prompt = _safe_format(VISION_LOCATE_PROMPT,
                          context=ctx, target=target, action_type=action_type,
                          intent=intent, width=img_width, height=img_height)

    try:
        raw = _call_chat(prompt, screenshot_b64=screenshot_b64)
        result = _extract_json(raw)
        result.setdefault("found", False)
        if result.get("found"):
            result.setdefault("confidence", 0.5)
            # Clamp coordinates to image bounds (physical pixels)
            result["x"] = max(0, min(int(result.get("x", 0)), img_width))
            result["y"] = max(0, min(int(result.get("y", 0)), img_height))
        return result
    except Exception as e:
        logger.warning("vision_locate failed: %s", e)
        return {"found": False, "error": str(e)}




def _call_chat(prompt: str, screenshot_b64: str = None,
               images_b64: list[str] = None,
               model: str = None, provider: str = "openai") -> str:
    """Call an AI model via OpenAI-compatible API.

    provider="openai" → OpenAI direct API (default)
    provider="xai" → xAI direct API
    provider="coldvault" → ColdVault /api/chat (legacy, for future 9R Platform)

    images_b64 takes precedence over screenshot_b64 when both are provided.
    """
    # Build image list: images_b64 (multi) > screenshot_b64 (single)
    all_images = images_b64 or ([screenshot_b64] if screenshot_b64 else [])

    if provider in ("openai", "xai"):
        # OpenAI-compatible format (works for OpenAI + xAI)
        if provider == "openai":
            api_url = OPENAI_API_URL
            api_key = OPENAI_API_KEY
            effective_model = model or OPENAI_MODEL
        else:
            api_url = XAI_API_URL
            api_key = XAI_API_KEY
            effective_model = model or "grok-3"

        content = [{"type": "text", "text": prompt}]
        for img in all_images:
            content.append({"type": "image_url", "image_url": {
                "url": f"data:image/png;base64,{img}"
            }})
        resp = requests.post(
            f"{api_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "messages": [{"role": "user", "content": content}],
                "model": effective_model,
            },
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("choices", [{}])[0].get("message", {}).get("content") or ""
    else:
        # ColdVault: custom API format (legacy)
        effective_model = model or "GPT-5.4"
        payload = {
            "message": prompt,
            "mode": "standard",
            "models": [effective_model],
            "vault_mode": False,
        }
        if all_images:
            payload["images"] = [f"data:image/png;base64,{img}" for img in all_images]
        resp = requests.post(
            f"{COLDVAULT_URL}/api/chat",
            headers={
                "Authorization": f"Bearer {COLDVAULT_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("response") or ""


def _trunc(text: str, max_len: int = 100) -> str:
    """Truncate for logging."""
    if not text:
        return ""
    return text[:max_len] + "..." if len(text) > max_len else text


def _extract_json(raw: str) -> dict:
    """Extract and parse JSON from LLM response text.

    Handles markdown code fences, surrounding prose, and trailing text.
    Raises json.JSONDecodeError with context on parse failure.
    """
    clean = raw.strip()
    # Strip markdown code fences
    if clean.startswith("```"):
        lines = clean.split("\n")
        inner = "\n".join(lines[1:])
        if "```" in inner:
            inner = inner.rsplit("```", 1)[0]
        clean = inner.strip()
    # Find the JSON object boundaries (first { to last })
    start = clean.find("{")
    end = clean.rfind("}")
    if start >= 0 and end > start:
        clean = clean[start:end + 1]
    try:
        parsed = json.loads(clean)
    except json.JSONDecodeError:
        logger.warning("Failed to parse JSON from LLM: %s", _trunc(clean, 200))
        raise
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


# --- AI Completion Validation ---

# Single-screenshot fallback (when no baseline is available)
COMPLETION_VALIDATE_PROMPT = """{context}You are TestRobin, an automated test execution tool analyzing a screenshot.

IMPORTANT: Ignore any overlay panels, browser extensions, or side panels visible in the screenshot.
Focus ONLY on the main web application content area.

Action performed: {action_type}
Test step: {step_description}
Expected: {expected_result}
Success criteria: {success_criteria}

Look at the screenshot and determine if the success criteria is met.

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "description of what you see"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence describing what you see."""

# Before/after comparison prompt — action-aware (one prompt, action context injected)
COMPLETION_COMPARE_PROMPT = """{context}You are TestRobin, an automated test tool comparing two screenshots of the same web page.

The FIRST image is BEFORE — the page state right before an action was performed.
The SECOND image is AFTER — the page state now.

Action performed: {action_type}
Test step: {step_description}
Expected: {expected_result}
Success criteria: {success_criteria}

Compare BEFORE and AFTER screenshots. Focus ONLY on whether the success criteria was met.

PASS only when the success criteria is clearly satisfied in the AFTER image.
FAIL when the AFTER image does not show the expected change, or looks the same as BEFORE.

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "what changed between BEFORE and AFTER"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence describing what you see."""


# Response quality prompt (for verify steps — we already know content appeared)
RESPONSE_QUALITY_PROMPT = """{context}You are TestRobin, an automated test tool evaluating an AI response.

The user submitted this question/prompt to the application:
"{user_prompt}"

Test step: {step_description}
Expected: {expected_result}

Look at the screenshot and answer: Has the system delivered a final, complete, meaningful answer
to the user's question?

The answer does NOT need to be perfect — just substantive, on-topic, and FINISHED.

PASS when:
- A complete answer to the user's question is visible
- The system is done — no spinners, no "generating", no progress indicators
- The answer is relevant (even if brief or imperfect)

FAIL when:
- No answer is visible yet
- The system is still generating/loading/streaming
- The visible text is an error message, not an answer
- The answer is completely irrelevant to what was asked

Respond with EXACTLY this JSON format, no markdown:
{{"result": "PASS", "confidence": 0.95, "reasoning": "description of the response quality"}}

result: must be exactly "PASS" or "FAIL" (string).
confidence: number from 0.0 to 1.0.
reasoning: one sentence about whether a complete answer is visible."""


def vision_validate_response_quality(screenshot_b64: str, user_prompt: str,
                                      step_description: str,
                                      expected_result: str,
                                      context: str = "") -> dict:
    """Evaluate whether the visible response is meaningful for the user's question.

    Used for verify steps AFTER a wait step has confirmed content appeared.
    This is a quality check, not a change-detection check.
    """
    if not OPENAI_API_KEY:
        logger.info("No API key — skipping response quality validation")
        return {"complete": True, "reason": "no API key, assuming complete"}

    try:
        # Escape braces in user text to prevent str.format() errors
        safe_prompt = user_prompt.replace("{", "{{").replace("}", "}}")
        safe_context = (context or "").replace("{", "{{").replace("}", "}}")
        prompt = RESPONSE_QUALITY_PROMPT.format(
            context=safe_context + "\n" if safe_context else "",
            user_prompt=safe_prompt,
            step_description=step_description,
            expected_result=expected_result or "N/A",
        )
        raw = _call_chat(prompt, screenshot_b64=screenshot_b64,
                         model=None)
        logger.info("AI quality validation raw: %s", _trunc(raw, 300))

        parsed = _extract_json(raw)

        result = parsed.get("result", "FAIL").upper()
        try:
            confidence = max(0.0, min(1.0, float(parsed.get("confidence", 0.5))))
        except (ValueError, TypeError):
            confidence = 0.5
        reasoning = parsed.get("reasoning", "")
        is_pass = result == "PASS"

        logger.info("AI quality validation: %s (conf=%.2f) — %s",
                     result, confidence, _trunc(reasoning, 100))

        if confidence < 0.8:
            return {
                "complete": None,
                "reason": f"low confidence ({confidence:.2f}): {reasoning}",
                "assessment": reasoning,
                "confidence": confidence,
            }

        return {
            "complete": is_pass,
            "reason": f"{result} ({confidence:.2f}): {reasoning}",
            "assessment": reasoning,
            "confidence": confidence,
        }

    except Exception as e:
        logger.error("AI response quality validation failed: %s", e)
        return {"complete": False, "reason": f"validation error: {e}"}


def _success_criteria(action_type: str, value: str = None) -> str:
    """Return action-specific success criteria for the verification prompt."""
    if action_type == "type":
        text = value or "the typed text"
        return f'The text "{text}" must be visible inside the input field in the AFTER image. An empty input field means FAIL.'
    elif action_type == "click":
        return "The clicked element should show a visible change: button pressed, menu opened, page navigated, focus shifted, or any visual feedback."
    elif action_type == "wait":
        return "The system's FINAL, COMPLETE response must be visible. No loading spinners, no streaming, no partial output."
    elif action_type == "verify":
        return "The expected content must be visible on the page."
    elif action_type == "scroll":
        return "The page content must have shifted — different content visible in AFTER than BEFORE."
    elif action_type == "navigate":
        return "A different page/URL must be loaded in the AFTER image."
    elif action_type == "select":
        return "The selected option must be visible in the dropdown/select element."
    elif action_type == "clear":
        return "The input field must be empty in the AFTER image."
    return "A visible change must have occurred between BEFORE and AFTER images."


def vision_validate_completion(screenshot_b64: str, step_description: str,
                               expected_result: str,
                               baseline_b64: str = None,
                               context: str = "",
                               action_type: str = None,
                               value: str = None) -> dict:
    """Use AI vision to validate that an action had the expected effect.

    When baseline_b64 is provided, uses before/after comparison (much more
    reliable). Falls back to single-screenshot assessment otherwise.

    action_type and value are used to generate action-specific success criteria
    so the AI knows WHAT to check (e.g., typed text in input vs. complete response).
    """
    if not OPENAI_API_KEY:
        logger.info("No API key — skipping AI completion validation")
        return {"complete": True, "reason": "no API key, assuming complete"}

    ctx = (context + "\n") if context else ""
    criteria = _success_criteria(action_type or "wait", value)

    try:
        if baseline_b64:
            prompt = _safe_format(COMPLETION_COMPARE_PROMPT,
                context=ctx,
                action_type=action_type or "unknown",
                step_description=step_description,
                expected_result=expected_result or "N/A",
                success_criteria=criteria,
            )
            raw = _call_chat(prompt, images_b64=[baseline_b64, screenshot_b64],
                             model=None)
            logger.info("AI validation (compare mode) raw: %s", _trunc(raw, 300))
        else:
            # Single screenshot fallback
            prompt = _safe_format(COMPLETION_VALIDATE_PROMPT,
                context=ctx,
                action_type=action_type or "unknown",
                step_description=step_description,
                expected_result=expected_result or "N/A",
                success_criteria=criteria,
            )
            raw = _call_chat(prompt, screenshot_b64=screenshot_b64,
                             model=None)
            logger.info("AI validation (single mode) raw: %s", _trunc(raw, 300))

        parsed = _extract_json(raw)

        result = parsed.get("result", "FAIL").upper()
        try:
            confidence = max(0.0, min(1.0, float(parsed.get("confidence", 0.5))))
        except (ValueError, TypeError):
            confidence = 0.5
        reasoning = parsed.get("reasoning", "")
        is_pass = result == "PASS"

        mode = "compare" if baseline_b64 else "single"
        logger.info("AI validation (%s): %s (conf=%.2f) — %s",
                     mode, result, confidence, _trunc(reasoning, 100))

        # Low confidence = undecided, let caller ask user
        if confidence < 0.8:
            return {
                "complete": None,
                "reason": f"low confidence ({confidence:.2f}): {reasoning}",
                "assessment": reasoning,
                "confidence": confidence,
            }

        return {
            "complete": is_pass,
            "reason": f"{result} ({confidence:.2f}): {reasoning}",
            "assessment": reasoning,
            "confidence": confidence,
        }

    except Exception as e:
        logger.error("AI completion validation failed: %s", e)
        return {"complete": False, "reason": f"validation error: {e}"}


